"""User-owned acceptance contracts, not editable through model tools.

Declarative checks run on the host without eval/regex. Python test suites execute
ONLY in a constrained Docker container. Read-only tests are not secret from code
running in that container; this is not a hardened hostile-code grading service.
"""
from __future__ import annotations
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from .util import AppError,atomic_json,digest,dumps,integer,now,read_bytes_limited,require_text,safe_workspace_path,uid

CHECK_KINDS={'contains','not_contains','all_of','any_of','json_equals','file_sha'}


def validate_suite(suite):
    if not isinstance(suite,dict) or set(suite)-{'title','checks','python_tests','feedback','image'}:raise AppError('验收契约字段无效')
    require_text(suite.get('title'),'验收标题',200)
    checks=suite.get('checks',[]);pytests=suite.get('python_tests',{})
    if not isinstance(checks,list) or len(checks)>200 or not isinstance(pytests,dict) or len(pytests)>30:raise AppError('验收条目超出限制')
    if not checks and not pytests:raise AppError('验收契约不能为空')
    for i,check in enumerate(checks):
        if not isinstance(check,dict) or check.get('kind') not in CHECK_KINDS:raise AppError('未知验收规则')
        if set(check)-{'id','kind','value','path','description'}:raise AppError('验收规则未知字段')
        require_text(check.get('id',str(i)),'规则ID',100)
        if check['kind'] in {'all_of','any_of'}:
            if not isinstance(check.get('value'),list) or not check['value'] or len(check['value'])>100 or not all(isinstance(x,str) and 0<len(x)<10000 for x in check['value']):raise AppError('规则需要非空字符串数组')
        elif check['kind'] in {'contains','not_contains','file_sha'}:require_text(check.get('value'),'规则值',10000)
        if check['kind'] in {'file_sha','json_equals'}:require_text(check.get('path'),'规则路径',500)
    for name,text in pytests.items():
        if not re.fullmatch(r'test_[A-Za-z0-9_]+\.py',name):raise AppError('验收测试文件必须是 test_*.py 简单文件名')
        require_text(text,'测试源码',200000)
    if type(suite.get('feedback',False)) is not bool:raise AppError('feedback 必须为布尔值')
    image=suite.get('image','python:3.12-slim')
    if not isinstance(image,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._/:@-]{1,180}',image):raise AppError('容器镜像引用无效')
    return {**copy.deepcopy(suite),'checks':checks,'python_tests':pytests,'feedback':suite.get('feedback',False),'image':image}


def tree_hash(root,workspace_format=False):
    files=[];total=0
    if not root.is_dir() or root.is_symlink():raise AppError('候选工作区不存在或为符号链接')
    for p in sorted(root.rglob('*')):
        if p.is_symlink():raise AppError('候选工作区不允许符号链接')
        if p.is_file():
            safe_workspace_path(root,p.relative_to(root).as_posix());raw=read_bytes_limited(p,2000000,'候选工作区文件超过2MB限制');total+=len(raw)
            if len(raw)>2000000 or total>30000000 or len(files)>=1000:raise AppError('候选工作区超过资源限制')
            files.append({'path':p.relative_to(root).as_posix(),'size':len(raw),'sha':digest(raw)} if workspace_format else
                         {'path':p.relative_to(root).as_posix(),'sha':digest(raw),'size':len(raw)})
    return digest(dumps(files))


class Acceptance:
    def __init__(self,store,workspace):self.store,self.workspace=store,workspace;self.root=store.path.parent/'acceptance'

    def install(self,pid,suite):
        self.store.project(pid);suite=validate_suite(suite);sid=uid('V');folder=self.root/pid;folder.mkdir(parents=True,exist_ok=True)
        path=folder/(sid+'.json');atomic_json(path,suite)
        obj=self.store.put_object(pid,'acceptance_suite',{'title':suite['title'],'sha':digest(dumps(suite)),'filename':path.name,
            'checks_count':len(suite['checks']),'python_tests_count':len(suite['python_tests']),'feedback':suite['feedback']},status='active',oid=sid)
        return obj

    def load(self,pid,sid):
        obj=self.store.object(pid,sid)
        if obj['kind']!='acceptance_suite' or obj['status']!='active':raise AppError('验收契约不存在或已停用')
        path=self.root/pid/obj['body']['filename']
        if path.is_symlink():raise AppError('验收文件不允许符号链接')
        try:suite=validate_suite(json.loads(path.read_text(encoding='utf-8')))
        except (OSError,ValueError) as exc:raise AppError('无法读取受保护验收契约') from exc
        if digest(dumps(suite))!=obj['body']['sha']:raise AppError('验收契约文件被修改，需重新安装版本',409)
        return obj,suite

    def declarative(self,suite,text,root=None):
        results=[]
        for i,check in enumerate(suite['checks']):
            kind=check['kind'];value=check.get('value');passed=False;error=''
            try:
                if kind=='contains':passed=value in text
                elif kind=='not_contains':passed=value not in text
                elif kind=='all_of':passed=all(x in text for x in value)
                elif kind=='any_of':passed=any(x in text for x in value)
                elif kind=='json_equals':
                    parsed=json.loads(text)
                    for key in check['path'].split('.'):
                        parsed=parsed[int(key)] if isinstance(parsed,list) else parsed[key]
                    passed=parsed==value
                elif kind=='file_sha':
                    if root is None:raise ValueError('没有文件工作区')
                    p=safe_workspace_path(root,check['path']);passed=p.is_file() and digest(read_bytes_limited(p,2000000,'验收文件超过2MB限制'))==value
            except (AppError,ValueError,KeyError,TypeError,IndexError,OSError) as exc:error=type(exc).__name__
            result={'id':check.get('id',str(i)),'passed':bool(passed),'kind':kind,'error':error}
            if suite['feedback']:result['description']=check.get('description','')
            results.append(result)
        return results

    def evaluate_text(self,rid,suite_id=None,text=None,record=True,candidate_id=None):
        r=self.store.run(rid);pid=r['project_id']
        suites=[s for s in self.store.objects(pid,'acceptance_suite') if s['status']=='active' and (not suite_id or s['id']==suite_id)]
        if not suites:return {'configured':False,'passed':False,'note':'未配置受保护验收契约'}
        text=r['report'] if text is None else text
        start=time.monotonic();all_results=[];requires_docker=False;suite_versions={};suite_outcomes={}
        root=self.workspace.root(pid)
        if candidate_id:
            obj=self.store.object(pid,candidate_id)
            if obj['kind']!='candidate':raise AppError('不是候选')
            root=self.store.path.parent/'branches'/candidate_id/'workspace'
        for entry in suites:
            obj,suite=self.load(pid,entry['id']);suite_versions[obj['id']]=obj['body']['sha']
            results=self.declarative(suite,text,root)
            suite_outcomes[obj['id']]=bool(results) and all(x['passed'] for x in results) and not suite['python_tests']
            all_results.extend({'suite_id':obj['id'],**x} for x in results)
            requires_docker |= bool(suite['python_tests'])
        result={'configured':True,'passed':bool(all_results) and all(x['passed'] for x in all_results) and not requires_docker,
            'declarative_passed':bool(all_results) and all(x['passed'] for x in all_results),'results':all_results,'requires_docker':requires_docker,
            'report_sha':digest(text),'suite_versions':suite_versions,'suite_outcomes':suite_outcomes,'workspace_sha':self.workspace.snapshot_hash(pid),
            'candidate_id':candidate_id,'candidate_workspace_sha':tree_hash(root) if candidate_id else None,'checker':'deterministic_user_contract','scope':'声明的有限条件，不是完整语义证明'}
        if record:
            saved=self.store.put_object(pid,'acceptance_result',result,rid,'passed' if result['passed'] else 'incomplete' if requires_docker else 'failed')
            for sid in suite_versions:self.store.link(pid,saved['id'],sid)
            self.store.metric(rid,'acceptance_text',time.monotonic()-start,checks=len(all_results))
        return result

    def request_docker(self,rid,suite_id,opid,candidate_id=None):
        r=self.store.run(rid);obj,suite=self.load(r['project_id'],suite_id)
        if not suite['python_tests']:raise AppError('该契约没有Python测试')
        if candidate_id:
            cand=self.store.object(r['project_id'],candidate_id)
            if cand['kind']!='candidate' or cand['run_id']!=rid:raise AppError('候选不属于此任务')
        payload={'suite_id':suite_id,'suite_sha':obj['body']['sha'],'snapshot_sha':self.workspace.snapshot_hash(r['project_id']),
                 'report_sha':digest(r['report']),'candidate_id':candidate_id,'candidate_sha':tree_hash(self.store.path.parent/'branches'/candidate_id/'workspace') if candidate_id else None,'image':suite['image'],'timeout':90,
                 'candidate_report_sha':digest(cand['body']['content']) if candidate_id else None,
                 'warning':'运行用户安装的固定验收测试；无网络、只读源码和测试，不执行宿主Python。'}
        return self.store.request_approval(rid,'protected_tests',payload,opid)

    def docker(self,pid,rid,payload):
        docker=shutil.which('docker')
        remote=os.getenv('AOVS_EXECUTION_GATEWAY')=='1'
        if not docker and not remote:raise AppError('未找到Docker；不在宿主机执行候选/验收代码')
        obj,suite=self.load(pid,payload['suite_id'])
        if obj['body']['sha']!=payload['suite_sha']:raise AppError('验收契约版本改变',409)
        if self.workspace.snapshot_hash(pid)!=payload['snapshot_sha']:raise AppError('批准后的工作区版本改变',409)
        r=self.store.run(rid)
        if digest(r['report'])!=payload['report_sha']:raise AppError('批准后的报告已变化',409)
        source=self.workspace.root(pid)
        if payload.get('candidate_id'):
            cand=self.store.object(pid,payload['candidate_id'])
            if cand['kind']!='candidate' or cand['run_id']!=rid:raise AppError('候选身份不匹配')
            if digest(cand['body']['content'])!=payload.get('candidate_report_sha'):raise AppError('批准后的候选报告变化，请重新审批',409)
            source=self.store.path.parent/'branches'/cand['id']/'workspace'
            if tree_hash(source)!=payload.get('candidate_sha'):raise AppError('批准后的候选文件变化',409)
        start=time.monotonic();name='aovs-verify-'+uid('');code=None;timeout=False;truncated=False
        if remote:
            from .sandbox import remote_python,snapshot_files,IMAGE
            if suite['image']!=IMAGE:raise AppError('远程验收只允许固定的 Python 镜像')
            snapshot=snapshot_files(source)
            files={'submission/'+name:raw for name,raw in snapshot.items()}
            files.update({'checks/'+name:text.encode('utf-8') for name,text in suite['python_tests'].items()})
            runner="import sys,unittest\nsys.path.insert(0,'/sandbox/workspace/submission')\nsuite=unittest.defaultTestLoader.discover('/sandbox/workspace/checks',pattern='test_*.py')\ncount=suite.countTestCases()\nresult=unittest.TextTestRunner(verbosity=2).run(suite)\nprint('AOVS_TEST_COUNT='+str(count))\nsys.exit(0 if count and result.wasSuccessful() else 1)\n"
            manifest=[({'path':n,'sha':digest(v),'size':len(v)} if payload.get('candidate_id') else
                       {'path':n,'size':len(v),'sha':digest(v)}) for n,v in snapshot.items()]
            expected=payload.get('candidate_sha') if payload.get('candidate_id') else payload['snapshot_sha']
            if digest(dumps(manifest))!=expected:raise AppError('复制期间验收源码发生变化',409)
            response=remote_python(files,runner,payload['timeout'])
            code=response['exit_code'];timeout=response['timed_out'];truncated=response['truncated']
            text=response['output'];raw=text.encode('utf-8')
        else:
            code,timeout,truncated,raw=self._local_docker(source,suite,payload,name)
            text=raw.decode('utf-8','replace')
        return self._record_docker(pid,rid,payload,obj,suite,r,source,start,code,timeout,truncated,raw,text)

    def _local_docker(self,source,suite,payload,name):
        docker=shutil.which('docker');timeout=False;truncated=False
        with tempfile.TemporaryDirectory(prefix='aovs-verifier-') as td:
            folder=Path(td);submission=folder/'submission';checks=folder/'checks';checks.mkdir();submission.mkdir()
            total=0;count=0
            for path in sorted(source.rglob('*')):
                if path.is_symlink():raise AppError('验收源码不允许符号链接')
                if not path.is_file():continue
                relative=path.relative_to(source).as_posix();safe_workspace_path(source,relative)
                raw=read_bytes_limited(path,2000000,'验收文件超过2MB限制');total+=len(raw);count+=1
                if total>30000000 or count>1000:raise AppError('验收工作区超过资源限制')
                target=safe_workspace_path(submission,relative);target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(raw)
            expected=payload.get('candidate_sha') if payload.get('candidate_id') else payload['snapshot_sha']
            if tree_hash(submission,workspace_format=not payload.get('candidate_id'))!=expected:raise AppError('复制期间验收源码发生变化',409)
            for filename,text in suite['python_tests'].items():(checks/filename).write_text(text,encoding='utf-8')
            # Fixed external runner rejects empty discovery; model cannot replace it.
            runner="""import sys,unittest\nsys.path.insert(0,'/submission')\nsuite=unittest.defaultTestLoader.discover('/checks',pattern='test_*.py')\ncount=suite.countTestCases()\nif count<1: print('AOVS_EMPTY_SUITE');sys.exit(3)\nresult=unittest.TextTestRunner(verbosity=2).run(suite)\nprint('AOVS_TEST_COUNT='+str(count))\nsys.exit(0 if result.wasSuccessful() else 1)\n"""
            (checks/'run.py').write_text(runner,encoding='utf-8')
            for directory in (checks,submission):
                directory.chmod(0o755)
                for p in directory.rglob('*'):p.chmod(0o755 if p.is_dir() else 0o444)
            cmd=[docker,'run','--rm','--pull=never','--name',name,'--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                 '--pids-limit','128','--memory','512m','--cpus','1','--user','65534:65534','--tmpfs','/tmp:rw,nosuid,size=64m',
                 '--mount',f'type=bind,src={submission.resolve()},dst=/submission,readonly',
                 '--mount',f'type=bind,src={checks.resolve()},dst=/checks,readonly','--workdir','/tmp','--env','PYTHONDONTWRITEBYTECODE=1',
                 suite['image'],'python','-I','/checks/run.py']
            log=folder/'log.txt'
            try:
                with log.open('wb') as out:
                    proc=subprocess.Popen(cmd,stdout=out,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL)
                    deadline=time.monotonic()+payload['timeout']
                    while proc.poll() is None:
                        if time.monotonic()>deadline or log.stat().st_size>2000000:
                            timeout=time.monotonic()>deadline;truncated=not timeout;proc.kill();proc.wait(timeout=10);break
                        time.sleep(.1)
                    code=proc.returncode
            finally:
                try:subprocess.run([docker,'rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15)
                except (OSError,subprocess.TimeoutExpired):pass
            with log.open('rb') as stream:raw=stream.read(200001)
            truncated=truncated or len(raw)>200000
            raw=raw[:200000]
        return code,timeout,truncated,raw

    def _record_docker(self,pid,rid,payload,obj,suite,r,source,start,code,timeout,truncated,raw,text):
        count=re.search(r'^AOVS_TEST_COUNT=([0-9]{1,9})\r?$',text,re.MULTILINE);count=int(count[1]) if count else 0
        evaluated_text=r['report'];current=False
        try:
            current=self.workspace.snapshot_hash(pid)==payload['snapshot_sha'] and digest(self.store.run(rid)['report'])==payload['report_sha']
            if payload.get('candidate_id'):
                cand=self.store.object(pid,payload['candidate_id']);evaluated_text=cand['body']['content']
                current=current and cand['kind']=='candidate' and cand['run_id']==rid and tree_hash(source)==payload.get('candidate_sha') and digest(evaluated_text)==payload.get('candidate_report_sha')
            current_suite,_=self.load(pid,payload['suite_id'])
            current=current and current_suite['body']['sha']==payload['suite_sha']
        except (AppError,OSError):current=False
        declared=self.declarative(suite,evaluated_text,source)
        passed=code==0 and count>0 and not timeout and not truncated and current and all(x['passed'] for x in declared)
        result={'passed':passed,'exit_code':code,'test_count':count,'timed_out':timeout,'output_limited':truncated,'snapshot_current':current,
            'workspace_sha':payload['snapshot_sha'],'report_sha':payload['report_sha'],'suite_versions':{obj['id']:obj['body']['sha']},
            'candidate_id':payload.get('candidate_id'),'candidate_report_sha':payload.get('candidate_report_sha'),
            'candidate_workspace_sha':payload.get('candidate_sha'),'log':text,'checker':'protected_tests_in_restricted_container',
            'scope':'仅用户测试范围；不证明恶意候选无法欺骗同容器测试，也不保证全部需求正确'}
        saved=self.store.put_object(pid,'acceptance_result',result,rid,'passed' if passed else 'failed')
        self.store.link(pid,saved['id'],obj['id'])
        self.store.metric(rid,'acceptance_docker',time.monotonic()-start,response_bytes=len(raw),passed=passed)
        return result
