from __future__ import annotations
import json
import os
import shutil
import subprocess
import tempfile
import time
import re
import threading
from pathlib import Path
from .util import AppError,digest,dumps,now,read_bytes_limited,safe_workspace_path,uid

FILE_CAP = 2_000_000

class Workspace:
    """Local files are user-approved. Untrusted Python is never executed on the host."""
    def __init__(self,directory: Path,store):
        self.directory=directory
        self.store=store
        self.lock=threading.RLock()
        self.store.workspace_snapshot=self.snapshot_hash

    def root(self,pid: str) -> Path:
        self.store.project(pid)
        path=self.directory/pid
        path.mkdir(parents=True,exist_ok=True)
        return path

    def files(self,pid: str) -> list[dict]:
        root=self.root(pid)
        result=[];total=0
        for path in sorted(root.rglob("*")):
            if path.is_symlink():raise AppError("工作区包含符号链接；请移除后继续")
            if path.is_file():
                rel=path.relative_to(root).as_posix()
                safe_workspace_path(root,rel)
                if len(result)>=1000:
                    raise AppError("工作区超出限制：最多1000文件、单文件2MB、总计30MB",413)
                raw=read_bytes_limited(path,FILE_CAP,"工作区文件超出2MB限制")
                size=len(raw)
                total+=size
                if total>30_000_000:
                    raise AppError("工作区超出限制：最多1000文件、单文件2MB、总计30MB",413)
                result.append({"path":rel,"size":size,"sha":digest(raw)})
        return result

    def snapshot_hash(self,pid: str) -> str:
        return digest(dumps(self.files(pid)))

    def read(self,pid: str,path: str,start: int = 1,lines: int = 100) -> dict:
        target=safe_workspace_path(self.root(pid),path)
        if not target.is_file():raise AppError("工作区文件不存在",404)
        raw=read_bytes_limited(target,FILE_CAP,"文件超出2MB限制")
        try:text=raw.decode("utf-8")
        except UnicodeDecodeError:raise AppError("只能读取UTF-8文本源码")
        all_lines=text.splitlines()
        selected=all_lines[max(0,start-1):max(0,start-1)+min(150,lines)]
        return {"path":path,"sha":digest(raw),"start_line":start,"total_lines":len(all_lines),
                "text":"\n".join(f"L{i}: {line}" for i,line in enumerate(selected,start)),"note":"代码读取记录不是资料引用；需要引用时先导入为资料。"}

    def request_write(self,rid: str,path: str,content: str,expected_sha: str,opid: str) -> dict:
        run=self.store.run(rid)
        target=safe_workspace_path(self.root(run["project_id"]),path)
        if len(content.encode("utf-8"))>1_000_000:raise AppError("提议文件超过1MB")
        current=digest(read_bytes_limited(target,FILE_CAP,"工作区文件超出2MB限制")) if target.exists() else ""
        if current!=expected_sha:raise AppError("文件基线已变化：先 read_file 获取当前 SHA；新文件使用空 SHA",409,"stale")
        return self.store.request_approval(rid,"write_file",{"path":path,"content":content,"expected_sha":current,"new_sha":digest(content)},opid)

    def request_tests(self,rid: str,opid: str) -> dict:
        r=self.store.run(rid)
        snapshot=self.snapshot_hash(r["project_id"])
        return self.store.request_approval(rid,"python_unittest",{"snapshot_sha":snapshot,"image":"python:3.12-slim",
                "command":["python","-m","unittest","discover","-v"],"timeout":90,
                "warning":"仅受限 Docker 容器：无网络、只读工作区、非root。不是经过安全审计的恶意代码沙箱。"},opid)

    def decide(self,aid: str,accept: bool) -> dict:
        with self.lock:
            with self.store.transaction() as c:
                row=c.execute("SELECT a.*,r.status run_status FROM approvals a JOIN runs r ON a.run_id=r.id WHERE a.id=?",(aid,)).fetchone()
                if not row:raise AppError("审批不存在",404)
                if row["status"]!="pending":raise AppError("审批已处理或结果未知，禁止重复执行",409)
                if row["run_status"] not in {"awaiting_approval","paused","interrupted"}:
                    raise AppError("任务必须停止在审批/暂停状态",409)
                a=dict(row);payload=json.loads(a["payload"])
                c.execute("UPDATE approvals SET status=? WHERE id=?",("executing" if accept else "rejected",aid))
            result={"accepted":accept}
            try:
                if accept and a["kind"]=="write_file":
                    result.update(self._write(a["project_id"],payload))
                elif accept and a["kind"]=="python_unittest":
                    result.update(self._tests(a["project_id"],payload))
                elif accept and a["kind"]=="protected_tests":
                    result.update(self.acceptance.docker(a["project_id"],a["run_id"],payload))
                elif accept:raise AppError("未知审批类型")
                status="approved" if accept else "rejected"
            except Exception as exc:
                result={"accepted":accept,"error":str(exc),"type":type(exc).__name__}
                status="failed"
            with self.store.transaction() as c:
                c.execute("UPDATE approvals SET status=?,result=? WHERE id=?",(status,dumps(result),aid))
                self.store.event_tx(c,a["run_id"],"approval_result",{"approval_id":aid,"kind":a["kind"],"status":status,"result":result})
                pending=c.execute("SELECT COUNT(*) FROM approvals WHERE run_id=? AND status='pending'",(a["run_id"],)).fetchone()[0]
                if not pending:
                    # Keep the native pending tool group: all call IDs still need results.
                    r=c.execute('SELECT checkpoint FROM runs WHERE id=?',(a['run_id'],)).fetchone()
                    cp=json.loads(r['checkpoint']);return_state=cp.pop('user_acceptance_return_state','paused')
                    c.execute("UPDATE runs SET status=?,checkpoint=?,updated=? WHERE id=? AND status='awaiting_approval'",(return_state,dumps(cp),now(),a['run_id']))
            return {"id":aid,"status":status,"result":result}

    def _write(self,pid: str,payload: dict) -> dict:
        root=self.root(pid)
        target=safe_workspace_path(root,payload["path"])
        current=digest(read_bytes_limited(target,FILE_CAP,"工作区文件超出2MB限制")) if target.exists() else ""
        if current!=payload["expected_sha"]:raise AppError("批准时文件已变化，拒绝覆盖",409)
        target.parent.mkdir(parents=True,exist_ok=True)
        # Dedicated application workspace; adversarial concurrent local processes are out of scope.
        fd,temp=tempfile.mkstemp(prefix=".aovs-",dir=target.parent)
        try:
            with os.fdopen(fd,"wb") as f:
                f.write(payload["content"].encode("utf-8"));f.flush();os.fsync(f.fileno())
            if (digest(read_bytes_limited(target,FILE_CAP,"工作区文件超出2MB限制")) if target.exists() else "")!=payload["expected_sha"]:
                raise AppError("写入前文件发生变化",409)
            os.replace(temp,target)
        finally:
            if os.path.exists(temp):os.unlink(temp)
        return {"path":payload["path"],"sha":digest(read_bytes_limited(target,FILE_CAP,"工作区文件超出2MB限制")),"note":"文件已写入；尚未证明其正确"}

    def _tests(self,pid: str,payload: dict) -> dict:
        if os.getenv('AOVS_EXECUTION_GATEWAY') == '1':
            from .sandbox import remote_python,snapshot_files,IMAGE
            if payload['image'] != IMAGE:raise AppError('远程执行只允许固定的 Python 镜像')
            if self.snapshot_hash(pid)!=payload['snapshot_sha']:raise AppError('测试所批准的工作区版本已变化',409)
            files=snapshot_files(self.root(pid))
            manifest=[{'path':name,'size':len(raw),'sha':digest(raw)} for name,raw in files.items()]
            if digest(dumps(manifest))!=payload['snapshot_sha']:raise AppError('复制期间工作区发生变化',409)
            code="import os,sys,unittest\nos.chdir('/sandbox/workspace')\nsys.path.insert(0,os.getcwd())\nsuite=unittest.defaultTestLoader.discover('.')\ncount=suite.countTestCases()\nresult=unittest.TextTestRunner(verbosity=2).run(suite)\nprint('AOVS_TEST_COUNT='+str(count))\nsys.exit(0 if count and result.wasSuccessful() else 1)\n"
            result=remote_python(files,code,payload['timeout']);text=result['output']
            source=self.store.add_source(pid,'Docker unittest 运行记录',text or '(无输出)',uri='test-log:'+uid(''))
            match=re.search(r'^AOVS_TEST_COUNT=([0-9]{1,9})\r?$',text,re.MULTILINE)
            return {'exit_code':result['exit_code'],'timed_out':result['timed_out'],'output_limited':result['truncated'],
                    'observed_test_count':int(match[1]) if match else None,'log':text,'source_id':source['id'],
                    'snapshot_sha':payload['snapshot_sha'],'note':'独立无网络容器；结果仅支持已执行测试的范围。'}
        docker=shutil.which("docker")
        if not docker:raise AppError("未找到 Docker；不会降级到宿主机执行。先安装/启动 Docker 并拉取 python:3.12-slim。")
        if self.snapshot_hash(pid)!=payload["snapshot_sha"]:raise AppError("测试所批准的工作区版本已变化",409)
        name="aovs-"+uid("")
        with tempfile.TemporaryDirectory(prefix="aovs-test-") as td:
            snapshot=Path(td)/"snapshot"
            shutil.copytree(self.root(pid),snapshot,symlinks=False)
            for p in snapshot.rglob("*"):
                if p.is_file():p.chmod(0o444)
                elif p.is_dir():p.chmod(0o755)
            snapshot.chmod(0o755)
            manifest=[]
            for p in sorted(snapshot.rglob("*")):
                if p.is_file():
                    raw=read_bytes_limited(p,FILE_CAP,"工作区文件超出2MB限制")
                    manifest.append({"path":p.relative_to(snapshot).as_posix(),"size":len(raw),"sha":digest(raw)})
            if digest(dumps(manifest))!=payload["snapshot_sha"]:raise AppError("复制期间工作区发生变化",409)
            cmd=[docker,"run","--rm","--pull=never","--name",name,"--network","none","--read-only",
                 "--cap-drop","ALL","--security-opt","no-new-privileges","--pids-limit","128","--memory","512m","--cpus","1",
                 "--user","65534:65534","--tmpfs","/tmp:rw,nosuid,size=64m","--mount",f"type=bind,src={snapshot.resolve()},dst=/workspace,readonly",
                 "--workdir","/workspace","--env","PYTHONDONTWRITEBYTECODE=1",payload["image"],*payload["command"]]
            log=Path(td)/"test.log";timed_out=False;output_limited=False
            try:
                with log.open("wb") as output:
                    process=subprocess.Popen(cmd,stdout=output,stderr=subprocess.STDOUT,stdin=subprocess.DEVNULL)
                    deadline=time.monotonic()+payload["timeout"]
                    while process.poll() is None:
                        if log.stat().st_size>2_000_000 or time.monotonic()>=deadline:
                            output_limited=log.stat().st_size>2_000_000
                            timed_out=not output_limited
                            process.kill();process.wait(timeout=10)
                            break
                        time.sleep(.1)
                    code=process.returncode
            finally:
                try:subprocess.run([docker,"rm","-f",name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15)
                except (OSError,subprocess.TimeoutExpired):pass
            with log.open("rb") as f:raw=f.read(200001)
            text=raw[:200000].decode("utf-8","replace")
            if len(raw)>200000:
                output_limited=True
                text+="\n[日志超过200KB，显示截断；本次不据此证明完整正确性]"
            source=self.store.add_source(pid,"Docker unittest 运行记录",f"工作区 SHA: {payload['snapshot_sha']}\n退出码: {code}\n超时: {timed_out}\n\n{text}",
                                         uri="test-log:"+name,logical_key="test-log:"+name)
            match=re.search(r"^Ran ([0-9]{1,9}) tests? in [^\r\n]*\r?$",text,re.MULTILINE)
            return {"exit_code":code,"timed_out":timed_out,"output_limited":output_limited,
                    "observed_test_count":int(match.group(1)) if match else None,"log":text,"source_id":source["id"],"snapshot_sha":payload["snapshot_sha"],
                    "note":"退出码只支持已执行测试范围；未证明无漏洞、无回归或测试覆盖完整。"}
