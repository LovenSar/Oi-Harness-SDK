from __future__ import annotations
import copy
import io
import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from aovs.config import Config,DEFAULT_PROFILE,validate_profile,validate_endpoint
from aovs.context import ContextBuilder,SYSTEM
from aovs.documents import extract_document
from aovs.engine import Engine
from aovs.net import public_addresses,json_request,fetch_public
from aovs.providers import Adapter,ModelResult,build_request,parse_result,tool_result_item
from aovs.server import Server
from aovs.service import Workbench,DataLock
from aovs.store import Store
from aovs.tools import SPECS,validate_args
from aovs.util import AppError,digest,dumps,safe_workspace_path

class Base(unittest.TestCase):
    runtime_mode="core"
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve()
        self.app=Workbench(self.root,lock=False,runtime_mode=self.runtime_mode)
        self.s=self.app.store
        self.p=self.s.create_project('测试项目','不得编造来源',False)
        self.source=self.s.add_source(self.p['id'],'上下文研究','上下文应该独立管理。\n证据要保留条件。\n实验未使用真实模型。','test:source')
    def tearDown(self):
        self.app.close();self.tmp.cleanup()
    def run_record(self):
        return self.s.create_run(self.p['id'],'研究上下文',['demo'])
    def citation(self,start=1,end=2):return f"[{self.source['id']}:L{start}-L{end}]"

class StoreTests(Base):
    def test_project_persists(self):
        self.assertEqual(Store(self.root/'research.sqlite3').project(self.p['id'])['title'],'测试项目')
    def test_same_source_is_deduplicated(self):
        again=self.s.add_source(self.p['id'],'上下文研究',self.source['text'],'test:source')
        self.assertEqual(again['id'],self.source['id'])
    def test_source_change_preserves_old_version(self):
        new=self.s.add_source(self.p['id'],'更新','更新后的资料','test:source')
        self.assertNotEqual(new['id'],self.source['id'])
        self.assertEqual(self.s.source(self.p['id'],self.source['id'])['active'],0)
        self.assertEqual(new['previous_id'],self.source['id'])
    def test_lexical_chinese_search(self):
        self.assertTrue(self.s.search(self.p['id'],'上下文'))
    def test_source_other_project_denied(self):
        p=self.s.create_project('另一项目')
        with self.assertRaises(AppError):self.s.source(p['id'],self.source['id'])
    def test_unread_citation_rejected(self):
        r=self.run_record()
        with self.s.connect() as c:
            _,errors=self.s.validate_citations(c,r['id'],self.citation())
        self.assertTrue(errors)
    def test_read_ranges_merge(self):
        r=self.run_record()
        self.s.read_source(self.p['id'],self.source['id'],1,1,r['id'])
        self.s.read_source(self.p['id'],self.source['id'],2,1,r['id'])
        with self.s.connect() as c:refs,errors=self.s.validate_citations(c,r['id'],self.citation())
        self.assertEqual(errors,[]);self.assertEqual(len(refs),1)
    def test_citation_with_gap_rejected(self):
        r=self.run_record()
        self.s.read_source(self.p['id'],self.source['id'],1,1,r['id'])
        self.s.read_source(self.p['id'],self.source['id'],3,1,r['id'])
        with self.s.connect() as c:_,errors=self.s.validate_citations(c,r['id'],self.citation(1,3))
        self.assertTrue(errors)
    def test_invalid_line_rejected(self):
        r=self.run_record()
        with self.s.connect() as c:_,errors=self.s.validate_citations(c,r['id'],self.citation(1,99))
        self.assertTrue(errors)
    def test_unknown_citation_rejected(self):
        r=self.run_record()
        with self.s.connect() as c:_,errors=self.s.validate_citations(c,r['id'],'[S000000000000:L1-L2]')
        self.assertTrue(errors)
    def test_claim_idempotency(self):
        r=self.run_record();self.s.read_source(self.p['id'],self.source['id'],1,3,r['id'])
        args=(r['id'],'陈述','reported','条件','未验证',[self.citation()],'operation-1')
        self.assertEqual(self.s.create_claim(*args)['id'],self.s.create_claim(*args)['id'])
        self.assertEqual(len(self.s.claims(self.p['id'])),1)
    def test_model_cannot_claim_reproduced(self):
        with self.assertRaises(AppError):self.s.create_claim(self.run_record()['id'],'x','reproduced','','',[],'op')
    def test_claim_stale_after_source_update(self):
        r=self.run_record();self.s.read_source(self.p['id'],self.source['id'],1,3,r['id'])
        self.s.create_claim(r['id'],'x','reported','','',[self.citation()],'op')
        self.s.add_source(self.p['id'],'更新','替代','test:source')
        self.assertEqual(self.s.claims(self.p['id'])[0]['status'],'stale')
    def test_report_requires_active_run(self):
        r=self.run_record()
        with self.assertRaises(AppError):self.s.submit_report(r['id'],'t','body',1)
    def test_report_reference_gate(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        with self.assertRaises(AppError):self.s.submit_report(r['id'],'t',self.citation(),1)
    def test_report_accept_and_invalidate(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        self.s.read_source(self.p['id'],self.source['id'],1,3,r['id'])
        self.s.submit_report(r['id'],'t','结果'+self.citation(),1)
        self.s.update_run(r['id'],status='needs_review');self.s.accept_report(r['id'])
        self.assertEqual(self.s.run(r['id'])['status'],'accepted')
        self.s.add_source(self.p['id'],'新版本','changed','test:source')
        self.assertEqual(self.s.run(r['id'])['status'],'stale')
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_constraint_revision_blocks_submit(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        self.s.update_project(self.p['id'],'测试','修改约束',False)
        with self.assertRaises(AppError):self.s.submit_report(r['id'],'t','body',1)
    def test_unknown_usage_keeps_reservation(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        cid=self.s.reserve_call(r['id'],DEFAULT_PROFILE,12000,'h')
        self.s.complete_call(cid,'unknown',None,None,1,'error')
        self.assertEqual(self.s.run(r['id'])['accounted_tokens'],12000)
    def test_usage_reconciles_reservation(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        cid=self.s.reserve_call(r['id'],DEFAULT_PROFILE,12000,'h')
        self.s.complete_call(cid,'received',100,200,1,'stop')
        self.assertEqual(self.s.run(r['id'])['accounted_tokens'],300)
        self.s.complete_call(cid,'received',1,1,1,'stop')
        self.assertEqual(self.s.run(r['id'])['accounted_tokens'],300)
    def test_reservation_enforces_budget(self):
        r=self.run_record();self.s.update_run(r['id'],status='running',max_budget=500)
        with self.assertRaises(AppError):self.s.reserve_call(r['id'],DEFAULT_PROFILE,501,'h')
        self.assertEqual(self.s.run(r['id'])['calls'],0)
    def test_recovery_marks_inflight_unknown(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        self.s.reserve_call(r['id'],DEFAULT_PROFILE,1000,'h');self.s.recovery()
        self.assertEqual(self.s.run(r['id'])['status'],'interrupted')
        self.assertEqual(self.s.call_log(r['id'])[0]['status'],'unknown')
    def test_operation_args_mismatch(self):
        r=self.run_record();self.s.operation('op',r['id'],'x',{'a':1})
        with self.assertRaises(AppError):self.s.operation('op',r['id'],'x',{'a':2})
    def test_backup_is_sqlite_consistent(self):
        target=self.root/'copy.db';self.s.backup(target)
        # sqlite3's context manager only manages transactions; closing the handle
        # releases the Windows file lock so TemporaryDirectory cleanup succeeds.
        c=sqlite3.connect(target)
        try:self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        finally:c.close()

class ConfigTests(Base):
    def test_key_is_not_in_public_config(self):
        p={**DEFAULT_PROFILE,'id':'local','provider':'local','protocol':'chat','base_url':'http://127.0.0.1:9000/v1','model':'test'}
        self.app.config.save_profile(p,'SUPER_SECRET',True)
        self.assertNotIn('SUPER_SECRET',dumps(self.app.config.public()))
        self.assertNotIn('SUPER_SECRET',self.app.config.path.read_text(encoding='utf-8'))
    def test_ephemeral_key_not_persisted(self):
        self.app.config.save_profile(DEFAULT_PROFILE,'TEMP_SECRET',False)
        self.assertNotIn('TEMP_SECRET',self.app.config.secret_path.read_text(encoding='utf-8'))
        self.assertEqual(self.app.config.key(DEFAULT_PROFILE),'TEMP_SECRET')
    def test_redacts_key(self):
        self.app.config.save_profile(DEFAULT_PROFILE,'HIDDEN_KEY',False)
        self.assertNotIn('HIDDEN_KEY',self.app.config.redact('oops HIDDEN_KEY'))
    def test_endpoint_credentials_rejected(self):
        with self.assertRaises(AppError):validate_endpoint('https://user:pass@api.example.com/v1')
    def test_remote_http_rejected(self):
        with self.assertRaises(AppError):validate_endpoint('http://api.example.com/v1')
    def test_endpoint_suffix_rejected(self):
        with self.assertRaises(AppError):validate_endpoint('https://api.example.com/v1/chat/completions')
    def test_extra_body_cannot_override_tools(self):
        with self.assertRaises(AppError):validate_profile({**DEFAULT_PROFILE,'extra_body':{'tools':[]}})
    def test_claude_effort_not_silently_ignored(self):
        with self.assertRaises(AppError):validate_profile({**DEFAULT_PROFILE,'provider':'claude','reasoning_effort':'max'})
    def test_context_budget_constraint(self):
        with self.assertRaises(AppError):validate_profile({**DEFAULT_PROFILE,'context_window':4096})
    def test_no_secret_header_override(self):
        with self.assertRaises(AppError):validate_profile({**DEFAULT_PROFILE,'extra_headers':{'Authorization':'Bearer x'}})
    def test_data_directory_lock(self):
        a=DataLock(self.root/'locktest')
        try:
            with self.assertRaises(AppError):DataLock(self.root/'locktest')
        finally:a.close()

class ProtocolTests(unittest.TestCase):
    def profile(self,protocol='chat'):
        return {**DEFAULT_PROFILE,'id':'p','provider':'openai','protocol':protocol,'model':'fixture','base_url':'https://api.example.com/v1'}

    def test_count_request_memoized_for_tiktoken(self):
        # Encoding a large payload costs seconds; repeated counts of the same
        # payload must hit the digest cache instead of re-encoding.
        import aovs.counting as counting
        calls=[]
        real=counting.count_text
        def spy(profile,text):
            calls.append(1);return len(text)+16
        counting.count_text=spy
        counting._CACHE.clear()
        try:
            profile={'id':'memo','token_counter':'tiktoken','tokenizer_encoding':'o200k_base'}
            body={'messages':[{'role':'user','content':'x'*5000}]}
            n1=counting.count_request(profile,body)
            n2=counting.count_request(profile,body)
            n3=counting.count_request(profile,{'messages':[{'role':'user','content':'y'*5000}]})
            n4=counting.count_request({'id':'memo2','token_counter':'utf8_proxy'},body)
            self.assertEqual(n1,n2)
            self.assertEqual(len(calls),3)  # n1 encode; n2 cache; n3 new payload; n4 proxy path
        finally:
            counting.count_text=real
    def test_chat_body(self):
        p=self.profile();p['reasoning_effort']='high';p['token_field']='max_completion_tokens'
        b=build_request(p,'instructions',[{'role':'user','content':'question'}],SPECS)
        self.assertEqual(b['messages'][0]['role'],'system');self.assertEqual(b['reasoning_effort'],'high');self.assertIn('max_completion_tokens',b)
    def test_responses_stateless(self):
        b=build_request(self.profile('responses'),'instructions',[{'role':'user','content':'q'}],SPECS)
        self.assertFalse(b['store']);self.assertIn('reasoning.encrypted_content',b['include']);self.assertEqual(b['tools'][0]['type'],'function')
        self.assertNotIn('messages',b)
    def test_chat_continuation_fields(self):
        message={'role':'assistant','content':None,'reasoning_content':'private fixture continuation','tool_calls':[{'id':'t1','type':'function','function':{'name':'list_sources','arguments':'{}'},'extra_content':{'google':{'thought_signature':'sig'}}}]}
        r=parse_result('chat',{'choices':[{'message':message,'finish_reason':'tool_calls'}]})
        self.assertEqual(r.native_items[0]['reasoning_content'],message['reasoning_content'])
        self.assertEqual(r.native_items[0]['tool_calls'][0]['extra_content'],message['tool_calls'][0]['extra_content'])
    def test_responses_encrypted_state_preserved(self):
        items=[{'id':'rs','type':'reasoning','encrypted_content':'opaque','summary':[]},{'id':'fc','type':'function_call','call_id':'call','name':'list_sources','arguments':'{}','status':'completed'}]
        r=parse_result('responses',{'status':'completed','output':items,'usage':{'input_tokens':12,'output_tokens':7}})
        self.assertEqual(r.native_items,items);self.assertEqual(r.calls[0]['id'],'call')
    def test_incomplete_detected(self):
        r=parse_result('responses',{'status':'incomplete','incomplete_details':{'reason':'max_output_tokens'},'output':[]})
        self.assertTrue(r.incomplete)
    def test_chat_length_detected(self):
        r=parse_result('chat',{'choices':[{'message':{'role':'assistant','content':'partial'},'finish_reason':'length'}]})
        self.assertTrue(r.incomplete)
    def test_refusal_preserved(self):
        r=parse_result('chat',{'choices':[{'message':{'role':'assistant','refusal':'declined','content':None},'finish_reason':'stop'}]})
        self.assertTrue(r.blocked)
    def test_duplicate_call_id_rejected(self):
        call={'id':'same','type':'function','function':{'name':'x','arguments':'{}'}}
        with self.assertRaises(AppError):parse_result('chat',{'choices':[{'message':{'tool_calls':[call,call]},'finish_reason':'tool_calls'}]})
    def test_unknown_finish_is_not_success(self):
        with self.assertRaises(AppError):parse_result('chat',{'choices':[{'message':{'content':'x'},'finish_reason':'unexpected'}]})
    def test_tool_result_formats(self):
        self.assertEqual(tool_result_item('responses','call',{})['type'],'function_call_output')
        self.assertEqual(tool_result_item('chat','call',{})['tool_call_id'],'call')
    def test_tool_args_extra_rejected(self):
        with self.assertRaises(AppError):validate_args('list_sources',{'shell':'rm'})
    def test_tool_args_bool_not_number(self):
        with self.assertRaises(AppError):validate_args('search_sources',{'query':'test','limit':True})
    def test_tool_args_unknown_tool(self):
        with self.assertRaises(AppError):validate_args('execute_shell',{'command':'x'})

class SecurityAndDocumentsTests(Base):
    def test_traversal_rejected(self):
        for path in ['../outside','C:\\secret','/etc/passwd','a/../../b','a\\..\\x','a/.env','NUL.txt']:
            with self.subTest(path=path),self.assertRaises(AppError):safe_workspace_path(self.root,path)
    def test_symlink_rejected(self):
        try:(self.root/'link').symlink_to(self.root/'other',target_is_directory=True)
        except OSError:self.skipTest('OS disallows symlinks')
        with self.assertRaises(AppError):safe_workspace_path(self.root,'link/file.py')
    def test_private_fetch_addresses_rejected(self):
        for ip in ['127.0.0.1','10.0.0.1','169.254.169.254','::1','::ffff:127.0.0.1']:
            with patch('aovs.net.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443))]):
                with self.subTest(ip=ip),self.assertRaises(AppError):public_addresses('example.com',443)
    def test_public_ip_accepted(self):
        with patch('aovs.net.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('93.184.216.34',443))]):
            self.assertEqual(public_addresses('example.com',443),['93.184.216.34'])
    def test_mixed_public_private_dns_rejected(self):
        records=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443)) for ip in ['93.184.216.34','10.0.0.1']]
        with patch('aovs.net.socket.getaddrinfo',return_value=records):
            with self.assertRaises(AppError):public_addresses('example.com',443)
    def test_html_script_not_ingested(self):
        title,text=extract_document(b'<html><title>Title</title><script>secret()</script><p>Evidence</p></html>','x.html')
        self.assertNotIn('secret()',text);self.assertIn('Evidence',text);self.assertEqual(title,'Title')
    def test_long_line_chunked(self):
        _,text=extract_document(('x'*5000).encode(),'x.txt')
        self.assertLessEqual(max(map(len,text.splitlines())),1200)
    def test_binary_rejected(self):
        with self.assertRaises(AppError):extract_document(b'\x00\x01\x02','a.exe')
    def test_network_permission_enforced(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        with self.assertRaises(AppError):self.app.engine.tools.execute(r['id'],'fetch_url',{'url':'https://example.com'},'op',1)
    def test_file_not_written_before_approval(self):
        r=self.run_record();a=self.app.workspace.request_write(r['id'],'example.py','print(1)','', 'op')
        self.assertFalse((self.app.workspace.root(self.p['id'])/'example.py').exists())
        self.assertEqual(a['status'],'pending')
    def test_file_write_after_approval(self):
        r=self.run_record();a=self.app.workspace.request_write(r['id'],'example.py','print(1)','', 'op')
        self.s.update_run(r['id'],status='awaiting_approval')
        result=self.app.workspace.decide(a['id'],True)
        self.assertEqual(result['status'],'approved')
        self.assertEqual((self.app.workspace.root(self.p['id'])/'example.py').read_text(encoding='utf-8'),'print(1)')
    def test_approval_cannot_replay(self):
        r=self.run_record();a=self.app.workspace.request_write(r['id'],'a.py','x','', 'op')
        self.s.update_run(r['id'],status='awaiting_approval');self.app.workspace.decide(a['id'],True)
        with self.assertRaises(AppError):self.app.workspace.decide(a['id'],True)
    def test_approval_checks_current_file(self):
        r=self.run_record();a=self.app.workspace.request_write(r['id'],'a.py','x','', 'op')
        (self.app.workspace.root(self.p['id'])/'a.py').write_text('changed')
        self.s.update_run(r['id'],status='awaiting_approval');result=self.app.workspace.decide(a['id'],True)
        self.assertEqual(result['status'],'failed')
        self.assertEqual((self.app.workspace.root(self.p['id'])/'a.py').read_text(encoding='utf-8'),'changed')
    def test_no_docker_does_not_execute_host(self):
        r=self.run_record();a=self.app.workspace.request_tests(r['id'],'op')
        self.s.update_run(r['id'],status='awaiting_approval')
        with patch('aovs.workspace.shutil.which',return_value=None),patch('aovs.workspace.subprocess.Popen') as popen:
            result=self.app.workspace.decide(a['id'],True)
            self.assertEqual(result['status'],'failed');popen.assert_not_called()
    def test_export_excludes_secrets_and_checkpoint(self):
        self.app.config.save_profile(DEFAULT_PROFILE,'NEVER_EXPORT_THIS',True)
        r=self.run_record();self.s.update_run(r['id'],checkpoint={'opaque':'PRIVATE_CONTINUATION'})
        data=self.app.project_export(self.p['id'])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            merged=b'\n'.join(z.read(name) for name in z.namelist())
        self.assertNotIn(b'NEVER_EXPORT_THIS',merged);self.assertNotIn(b'PRIVATE_CONTINUATION',merged)

class EngineTests(Base):
    runtime_mode="legacy"
    def test_demo_end_to_end(self):
        r=self.app.engine.create(self.p['id'],'研究上下文',['demo'],'demo')
        r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error']);self.assertEqual(r['calls'],6)
        self.assertIn('离线演示',r['report']);self.assertTrue(r['review']);self.assertEqual(r['verification']['semantics'],'not_verified')
    def test_budget_stops_and_resumes(self):
        r=self.app.engine.create(self.p['id'],'研究上下文',['demo'],max_calls=2)
        r=self.app.engine.wait(r['id']);self.assertEqual(r['status'],'budget')
        self.app.engine.resume(r['id'],max_calls=10)
        r=self.app.engine.wait(r['id']);self.assertEqual(r['status'],'needs_review',r['error'])
    def test_stage_handoff(self):
        p={**DEFAULT_PROFILE,'id':'demo2','name':'演示B'};self.app.config.save_profile(p)
        r=self.app.engine.create(self.p['id'],'研究上下文',['demo','demo2'],rotate_every=2)
        r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error'])
        used={c['profile_id'] for c in self.s.call_log(r['id'])}
        self.assertEqual(used,{'demo','demo2'})
    def test_incomplete_does_not_execute_tool(self):
        class Incomplete:
            def complete(self,*a,**kw):return ModelResult('partial',[{'id':'x','name':'update_plan','arguments':'{"plan":"wrong","open_questions":""}'}],[],'length',1,2,True)
        self.app.engine.adapter=Incomplete()
        r=self.app.engine.create(self.p['id'],'研究',['demo']);r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'incomplete');self.assertEqual(r['plan'],'')
    def test_pause_before_tools(self):
        entered=threading.Event();release=threading.Event()
        class Slow:
            def complete(self,*a,**kw):
                entered.set();release.wait(3)
                return ModelResult('',[{'id':'x','name':'update_plan','arguments':'{"plan":"notyet","open_questions":""}'}],[{'role':'assistant','content':None,'tool_calls':[{'id':'x','type':'function','function':{'name':'update_plan','arguments':'{"plan":"notyet","open_questions":""}'}}]}],'tool_calls',10,10)
        self.app.engine.adapter=Slow();r=self.app.engine.create(self.p['id'],'研究',['demo'])
        self.assertTrue(entered.wait(3));self.app.engine.pause(r['id']);release.set()
        r=self.app.engine.wait(r['id']);self.assertEqual(r['status'],'paused');self.assertEqual(r['plan'],'')
        self.assertTrue(r['checkpoint']['pending'])
    def test_no_credentials_no_request_or_budget(self):
        p={**DEFAULT_PROFILE,'id':'missing','provider':'custom','protocol':'chat','base_url':'https://example.com/v1','model':'x','api_key_env':'AOVS_TEST_MISSING_KEY'}
        self.app.config.save_profile(p)
        r=self.app.engine.create(self.p['id'],'研究',['missing']);r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'error');self.assertEqual(r['calls'],0)
    def test_constraints_not_silently_truncated(self):
        self.s.update_project(self.p['id'],'项目','非常重要的约束'*1500,False)
        r=self.run_record();p={**DEFAULT_PROFILE,'input_budget':10000}
        with self.assertRaises(AppError):ContextBuilder(self.s).build(r,p,SPECS)
    def test_seed_previous_research(self):
        result=self.app.seed_previous(self.p['id'])
        self.assertGreaterEqual(len(result['imported']),11)
        titles=[x['title'] for x in self.s.sources(self.p['id'])]
        self.assertTrue(any('research_dossier' in t for t in titles))
        self.assertTrue(any('literature_matrix' in t for t in titles))
    def test_failed_model_call_no_hidden_retry(self):
        class Fail:
            count=0
            def complete(self,*a,**kw):
                self.count+=1;raise AppError('HTTP 429 test',502,'http_429')
        fail=Fail();self.app.engine.adapter=fail
        r=self.app.engine.create(self.p['id'],'研究',['demo']);r=self.app.engine.wait(r['id'])
        self.assertEqual(fail.count,1);self.assertEqual(r['status'],'error');self.assertGreater(r['accounted_tokens'],0)

class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def do_GET(self):
        raw=dumps({'data':[{'id':'fixture-chat'},{'id':'fixture-responses'}]}).encode()
        self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append((self.path,body,dict(self.headers)))
        response=self.server.reply(self.path,body)
        raw=dumps(response).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)

class HTTPIntegrationTests(Base):
    runtime_mode="legacy"
    def setUp(self):
        super().setUp()
        self.provider=ThreadingHTTPServer(('127.0.0.1',0),FixtureHandler);self.provider.requests=[]
        self.provider.reply=lambda path,b:{'choices':[{'message':{'role':'assistant','content':'fixture response'},'finish_reason':'stop'}],'usage':{'prompt_tokens':10,'completion_tokens':5}}
        self.thread=threading.Thread(target=self.provider.serve_forever,daemon=True);self.thread.start()
        self.server=Server(self.app,0,token='local-test-token');self.webthread=threading.Thread(target=self.server.serve_forever,daemon=True);self.webthread.start()
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.provider.shutdown();self.provider.server_close()
        super().tearDown()
    def profile(self,protocol='chat'):
        return {**DEFAULT_PROFILE,'id':'http-'+protocol,'name':'HTTP fixture','provider':'local','protocol':protocol,'base_url':f'http://127.0.0.1:{self.provider.server_port}/v1','model':'fixture-'+protocol,'context_window':65536,'input_budget':32000}
    def request(self,path,body=None,token='local-test-token',origin=None):
        headers={'X-AOVS-Token':token}
        if body is not None:headers['Content-Type']='application/json'
        if origin:headers['Origin']=origin
        req=urllib.request.Request(self.server.origin+path,data=dumps(body).encode() if body is not None else None,headers=headers)
        return urllib.request.urlopen(req,timeout=10)
    def test_http_adapter_text(self):
        p=self.profile();b=build_request(p,'s',[{'role':'user','content':'hello'}],None)
        r=Adapter().complete(p,'fixture-key',b)
        self.assertEqual(r.text,'fixture response');self.assertEqual(r.input_tokens,10)
        self.assertEqual(self.provider.requests[0][2]['Authorization'],'Bearer fixture-key')
    def test_http_models_listing(self):
        self.assertEqual(Adapter().models(self.profile(),''),['fixture-chat','fixture-responses'])
    def test_local_api_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:self.request('/api/bootstrap',token='wrong')
        self.assertEqual(cm.exception.code,401)
    def test_local_api_reconciles_only_with_token_and_exposes_exact_call(self):
        run=self.run_record();rid=run['id'];args={'action':'submit','payload_json':'{"answer":"fixture"}'}
        opid=f'{rid}:0:call-1';checkpoint={'pending':{'items':[],'calls':[
            {'id':'call-1','name':'ctfy_action','arguments':dumps(args)}],
            'results':[],'next':0,'step':0,'text':''}}
        self.s.operation(opid,rid,'ctfy_action',args);self.s.mark_operation_unknown(opid,'timeout')
        self.s.update_run(rid,status='needs_reconciliation',checkpoint=checkpoint)
        with self.assertRaises(urllib.error.HTTPError) as cm:self.request(f'/api/runs/{rid}',token='wrong')
        self.assertEqual(cm.exception.code,401)
        cm.exception.close()
        with self.request(f'/api/runs/{rid}') as response:detail=json.load(response)
        self.assertEqual(detail['run']['reconciliation'][0]['arguments'],args)
        body={'operation_id':opid,'outcome':'completed','evidence':'fixture platform record','confirmed':True}
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.request(f'/api/runs/{rid}/reconcile',body,token='wrong')
        self.assertEqual(cm.exception.code,401)
        cm.exception.close()
        with self.request(f'/api/runs/{rid}/reconcile',body) as response:saved=json.load(response)
        self.assertEqual(saved['status'],'paused')
    def test_local_api_rejects_cross_origin(self):
        for _ in range(10):
            with self.assertRaises(urllib.error.HTTPError) as cm:self.request('/api/projects',{'title':'bad'},origin='https://evil.invalid')
            self.assertEqual(cm.exception.code,403)
    def test_static_has_csp(self):
        with self.request('/') as r:
            self.assertIn("frame-ancestors 'none'",r.headers['Content-Security-Policy'])
            self.assertIn(b'AOVS',r.read())
    def test_http_project_and_import(self):
        with self.request('/api/projects',{'title':'API project'}) as response:p=json.load(response)
        with self.request('/api/projects/'+p['id']+'/sources',{'title':'input','text':'first\nsecond'}) as response:source=json.load(response)
        with self.request('/api/projects/'+p['id']+'/sources/'+source['id']) as response:data=json.load(response)
        self.assertIn('first',data['text'])
    def test_http_unknown_route(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:self.request('/api/not-a-route')
        self.assertEqual(cm.exception.code,404)
    def test_chat_full_tool_loop_over_http(self):
        counter=[0]
        def reply(path,b):
            index=counter[0];counter[0]+=1
            if index==0:name,args='read_source',{'source_id':self.source['id'],'start_line':1,'max_lines':3}
            elif index==1:
                self.assertIn('reasoning_content',b['messages'][-2])
                name,args='finish_report',{'title':'HTTP报告','markdown':'候选报告 '+self.citation()}
            else:raise AssertionError('unexpected extra call')
            return {'choices':[{'message':{'role':'assistant','content':None,'reasoning_content':'opaque fixture','tool_calls':[{'id':'call'+str(index),'type':'function','function':{'name':name,'arguments':dumps(args)}}]},'finish_reason':'tool_calls'}],'usage':{'prompt_tokens':50,'completion_tokens':20}}
        self.provider.reply=reply;p=self.profile();self.app.config.save_profile(p)
        r=self.app.engine.create(self.p['id'],'上下文研究',[p['id']]);r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error']);self.assertEqual(r['calls'],2)
    def test_responses_full_tool_loop_over_http(self):
        counter=[0]
        def reply(path,b):
            self.assertEqual(path,'/v1/responses');self.assertFalse(b['store'])
            index=counter[0];counter[0]+=1
            if index==0:name,args='read_source',{'source_id':self.source['id'],'start_line':1,'max_lines':3}
            else:
                self.assertTrue(any(x.get('type')=='function_call_output' for x in b['input']))
                self.assertTrue(any(x.get('encrypted_content')=='opaque' for x in b['input']))
                name,args='finish_report',{'title':'Responses报告','markdown':'来源报告 '+self.citation()}
            return {'status':'completed','output':[{'id':'rs'+str(index),'type':'reasoning','summary':[],'encrypted_content':'opaque'},
                {'id':'fc'+str(index),'type':'function_call','call_id':'rc'+str(index),'name':name,'arguments':dumps(args),'status':'completed'}],
                'usage':{'input_tokens':50,'output_tokens':20}}
        self.provider.reply=reply;p=self.profile('responses');self.app.config.save_profile(p)
        r=self.app.engine.create(self.p['id'],'上下文研究',[p['id']]);r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error']);self.assertEqual(r['calls'],2)


class AdditionalSafetyTests(Base):
    def test_finalize_skips_subsequent_tool_actions(self):
        class Batch:
            def complete(self,*a,**kw):
                calls=[{'id':'finish','name':'finish_report','arguments':dumps({'title':'test','markdown':'A candidate, not a proof.'})},
                    {'id':'write','name':'propose_file','arguments':dumps({'path':'never.py','content':'bad','expected_sha':''})}]
                native=[{'role':'assistant','content':None,'tool_calls':[{'id':x['id'],'type':'function','function':{'name':x['name'],'arguments':x['arguments']}} for x in calls]}]
                return ModelResult('',calls,native,'tool_calls',10,10)
        self.app.engine.adapter=Batch()
        r=self.app.engine.create(self.p['id'],'finish once',['demo']);r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error'])
        self.assertEqual(self.s.approvals(self.p['id']),[])
        self.assertFalse((self.app.workspace.root(self.p['id'])/'never.py').exists())
    def test_resume_review_does_not_regenerate_report(self):
        r=self.s.create_run(self.p['id'],'review only',['demo'],reviewer='demo')
        self.s.update_run(r['id'],status='running')
        self.s.submit_report(r['id'],'original','keep this exact report',1)
        self.s.update_run(r['id'],status='paused',checkpoint={'phase':'review'})
        self.app.engine.resume(r['id']);r=self.app.engine.wait(r['id'])
        self.assertEqual(r['status'],'needs_review',r['error'])
        self.assertEqual(r['report'],'keep this exact report')
        self.assertEqual(r['calls'],1)
    def test_user_amendments_preserved_in_full(self):
        r=self.run_record();note='mandatory constraint: '+('abcdef'*200)
        self.s.event(r['id'],'user_note',{'text':note})
        for i in range(20):self.s.event(r['id'],'tool_result',{'noise':i})
        p={**DEFAULT_PROFILE,'context_window':65536,'input_budget':32000}
        _,history,_=ContextBuilder(self.s).build(r,p,SPECS)
        self.assertIn(note,history[0]['content'])
    def test_report_accept_rechecks_workspace(self):
        r=self.run_record();self.s.update_run(r['id'],status='running')
        self.s.submit_report(r['id'],'x','candidate',1)
        self.s.update_run(r['id'],status='needs_review')
        (self.app.workspace.root(self.p['id'])/'changed.py').write_text('x=2')
        with self.assertRaises(AppError):self.s.accept_report(r['id'])
    def test_boolean_fields_reject_truthy_strings(self):
        from aovs.server import flag
        for val in ['false','true',1,0,None,[]]:
            with self.subTest(value=val):
                with self.assertRaises(AppError):flag({'accept':val},'accept')
        self.assertFalse(flag({'accept':False},'accept'))
        self.assertTrue(flag({'accept':True},'accept'))

if __name__=='__main__':unittest.main()
