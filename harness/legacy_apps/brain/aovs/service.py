from __future__ import annotations
import base64
import io
import json
import os
import shutil
import threading
import zipfile
from pathlib import Path
from . import __version__
from .config import Config,validate_profile
from .documents import extract_document
from .engine import Engine
from .net import fetch_public
from .providers import Adapter,build_request
from .research import ResearchStore as Store
from .util import AppError,dumps,require_text,now
from .workspace import Workspace

class DataLock:
    def __init__(self,directory: Path):
        directory.mkdir(parents=True,exist_ok=True)
        self.file=(directory/".instance.lock").open("a+b")
        try:
            if os.name=="nt":
                import msvcrt
                # Do not append to or write a byte already locked by another process.
                if os.fstat(self.file.fileno()).st_size == 0:
                    self.file.write(b"0");self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            self.file.close();raise AppError("该数据目录已有进程在使用。不要同时启动两个实例；也不要共享SQLite文件到网络盘。")
    def close(self):
        if self.file.closed:return
        if os.name=="nt":
            import msvcrt
            self.file.seek(0);msvcrt.locking(self.file.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            fcntl.flock(self.file.fileno(),fcntl.LOCK_UN)
        self.file.close()


class Workbench:
    def __init__(self,directory: Path,adapter=None,lock: bool = True,recover: bool = True,
                 runtime_mode: str = "core"):
        if runtime_mode not in {"legacy","core"}:raise ValueError("runtime_mode must be legacy or core")
        self.directory=directory.resolve()
        self.runtime_mode=runtime_mode
        restore_marker=self.directory/'.restore-in-progress'
        if restore_marker.exists() or restore_marker.is_symlink():
            raise AppError('数据恢复尚未完成（.restore-in-progress）；完成所有卷恢复后才能启动。',409)
        self._close_lock=threading.Lock();self._closed=False
        self.runtime_store=None
        self.data_lock=DataLock(self.directory) if lock else None
        try:
            if restore_marker.exists() or restore_marker.is_symlink():
                raise AppError('数据恢复尚未完成（.restore-in-progress）；完成所有卷恢复后才能启动。',409)
            # A killed backup may have filled the volume. Reclaim only owned
            # fixed slots before config/SQLite startup needs any free space.
            if self.data_lock:self._backup_scratch(self.directory/'auto_backups')
            self.config=Config(self.directory)
            self.store=Store(self.directory/"research.sqlite3")
            if recover:self.store.recovery()
            if runtime_mode=="core":
                from agent_runtime.storage import SQLiteRuntimeStore
                self.runtime_store=SQLiteRuntimeStore(self.directory/"agent-runtime.sqlite3")
                if recover:self.runtime_store.recover_interrupted()
            self.workspace=Workspace(self.directory/"workspaces",self.store)
            from .verification import Acceptance
            self.workspace.acceptance=Acceptance(self.store,self.workspace)
            self.store.validate_acceptance_file=self.workspace.acceptance.load
            self.engine=Engine(self.store,self.config,self.workspace,adapter,
                               runtime_store=self.runtime_store,runtime_mode=runtime_mode)
            if runtime_mode=="core" and recover:self.engine.recover_domain_outcomes()
            self.adapter=adapter or Adapter()
            from .jobs import Tickets
            self.tickets=Tickets(self)
            from .unattended import Missions
            self.missions=Missions(self)
            self._verify_wiring()
        except BaseException as exc:
            try:self.close()
            except BaseException as cleanup_error:
                exc.add_note('启动清理失败：'+type(cleanup_error).__name__)
            raise

    def _verify_wiring(self):
        # Budget admission, mission settlement and acceptance-file gates are runtime-attached
        # hooks; a missing one must fail startup loudly instead of silently disabling a gate.
        missing=[name for name in ("missions","authorize_call_tx","settle_mission_call_tx",
                                   "validate_acceptance_file","workspace_snapshot") if not hasattr(self.store,name)]
        if not hasattr(self.engine,"missions"):missing.append("engine.missions")
        if not hasattr(self.workspace,"acceptance"):missing.append("workspace.acceptance")
        if self.runtime_mode=="core" and self.runtime_store is None:missing.append("runtime_store")
        if missing:raise AppError("运行时组件装配不完整，拒绝启动："+",".join(missing))

    def close(self):
        with self._close_lock:
            if self._closed:return
            errors=[];drained=True
            for name in ('missions','tickets'):
                worker=getattr(self,name,None)
                if worker is None:continue
                try:worker.close()
                except Exception as exc:errors.append(exc)
                # Their bounded close attempts may return with a scheduler still writing.
                try:
                    if worker.thread:worker.thread.join()
                except Exception as exc:errors.append(exc);drained=False
            engine=getattr(self,'engine',None)
            if engine is not None:
                try:engine.shutdown()
                except Exception as exc:errors.append(exc)
                try:engine.pool.shutdown(wait=True,cancel_futures=True)
                except Exception as exc:errors.append(exc);drained=False
            if drained:
                runtime_store=getattr(self,"runtime_store",None)
                if runtime_store is not None:
                    try:runtime_store.close()
                    except Exception as exc:errors.append(exc);drained=False
            # Never let another instance acquire the directory while old writers remain.
            if drained:
                if self.data_lock:self.data_lock.close()
                self._closed=True
            if errors:raise errors[0]

    def public_run(self,r: dict,details: bool = False) -> dict:
        result={k:v for k,v in r.items() if k not in {"checkpoint","request_fingerprint"}}
        cp=r["checkpoint"]
        result["checkpoint_summary"]={k:cp.get(k) for k in ("profile_id","protocol","epoch_id","epoch_steps","project_revision")}
        result["checkpoint_summary"]["pending_tool_count"]=max(0,len((cp.get("pending") or {}).get("calls",[]))-(cp.get("pending") or {}).get("next",0))
        if details and r["status"]=="needs_reconciliation":
            result["reconciliation"]=self.store.reconciliation_details(r["id"])
        if not details:
            result.pop("report",None);result.pop("review",None)
        return result

    def demo(self) -> dict:
        p=self.store.create_project("示例 · 长期研究与证据管理","只使用演示资料；不得把固定脚本输出当作真实模型研究。",False)
        self.store.add_source(p["id"],"演示材料：上下文与研究状态",
            "[离线演示资料，不是外部研究论文]\n长期研究应把原始资料和模型临时上下文分开保存。\n每项结论应记录来源、条件、限制与尚未验证事项。\n引用存在不等于结论得到语义证明。\n模型交接不能直接迁移内部推理状态。\n本例没有进行真实模型调用或性能实验。",uri="demo:context-v1")
        self.store.add_source(p["id"],"演示材料：故障与版本",
            "[离线演示资料]\n任务中断不意味着已经完成的工具效果没有发生。\n代码或资料更新后，需要重新检查依赖旧版本的结论。\n模型提交报告后，仍需用户检查并确认。",uri="demo:recovery-v1")
        run=self.engine.create(p["id"],"研究上下文、证据与任务恢复，列出实现原则和未验证边界。",["demo"],"demo")
        return {"project":p,"run":self.public_run(run)}

    def research_demo(self):
        """Exercise upgraded mechanisms with labelled deterministic fixtures, no keys."""
        from .world import plan
        p=self.store.create_project(f'研究机制演示 · {__version__}','仅离线固定脚本。区分模拟、运行测试和真实模型效果；不得把未验证条件省略。',False)
        source=self.store.add_source(p['id'],'研究机制的验证范围','[离线演示资料]\n上下文必须保留原文、适用条件和限制。\n没有调用真实模型；没有Windows或Docker实机验证。\n引用校验不等于语义证明。','demo:v020')
        self.store.add_bundle(p['id'],'原文＋条件＋未验证范围',[{'source_id':source['id'],'start_line':1,'end_line':4}],
            'Linux离线执行；固定脚本模型；非真实性能实验','不证明模型能力、泛化或完整语义正确性','保留原文不保证每次正确使用',True)
        self.workspace.acceptance.install(p['id'],{'title':'演示输出诚实性','checks':[{'kind':'contains','value':'固定脚本'},{'kind':'contains','value':'没有调用真实 API'}],'feedback':True})
        model={'initial':{'modified':False,'checked':False},'goal':{'modified':True,'checked':True},
               'actions':[{'name':'propose_change','preconditions':{'modified':False},'effects':{'modified':True},'cost':1},
                          {'name':'verify','preconditions':{'modified':True},'effects':{'checked':True},'cost':2}],
               'scope':'纯有限状态演示','limitations':'未连接真实代码执行，不等于世界行为证明'}
        world=self.store.put_object(p['id'],'world_model',{'model':model,'validated_transitions':0,'prediction_errors':[]},status='proposed')
        pred=self.store.put_object(p['id'],'prediction',{'model_id':world['id'],**plan(model)},status='predicted');self.store.link(p['id'],pred['id'],world['id'])
        run=self.engine.create(p['id'],'研究上下文、条件、版本与验收边界，保留未验证项。',['demo'],'demo',max_calls=20,max_budget=600000,
                              options={'search_mode':'best_of','branch_tool_turns':0,'require_acceptance_suite':True})
        return {'project':p,'run':self.public_run(run),'note':'真实调用数为0；可在研究控制台查看候选、证据与验收'}

    def seed_previous(self,pid: str) -> dict:
        self.store.project(pid)
        root=Path(__file__).resolve().parent.parent
        paths=list((root/'examples'/'research_r01').glob('*'))
        paths+=list((root/'examples'/'reference_material').glob('*'))
        imported=[]
        for path in paths:
            if not path.is_file() or path.suffix not in {'.md','.json','.py'}:continue
            text=path.read_text(encoding='utf-8');name=path.relative_to(root).as_posix()
            title,extracted=extract_document(text.encode(),path.name)
            source=self.store.add_source(pid,'示例研究 · '+title,extracted,'bundled:'+name,'bundled:'+name,raw=text.encode())
            imported.append(source['id'])
        return {'imported':imported,'note':'已导入随产品提供的研究示例；示例结论和数值仍需独立验证。'}

    def import_file(self,pid: str,body: dict) -> dict:
        if "data_base64" in body:
            require_text(body["file_name"],"文件名",300)
            try:raw=base64.b64decode(body["data_base64"],validate=True)
            except (ValueError,TypeError):raise AppError("文件编码无效")
            title,text=extract_document(raw,body["file_name"],body.get("media_type",""))
            s=self.store.add_source(pid,body.get("title") or title,text,body.get("uri") or "upload:"+body["file_name"],
                                    body.get("logical_key") or "upload:"+body["file_name"],raw,body.get("media_type","text/plain"))
        else:
            require_text(body.get("text"),"资料正文",2_000_000)
            title,text=extract_document(body["text"].encode(),body.get("title") or "手动资料")
            s=self.store.add_source(pid,body.get("title") or title,text,body.get("uri",""),body.get("logical_key"))
        return {k:v for k,v in s.items() if k!="text"}

    def import_url(self,pid: str,url: str) -> dict:
        p=self.store.project(pid)
        if not p["allow_network"]:raise AppError("请先在项目设置中授权联网读取",403)
        require_text(url,"URL",3000)
        final,ct,raw=fetch_public(url)
        title,text=extract_document(raw,final.rsplit("/",1)[-1] or "网页",ct)
        s=self.store.add_source(pid,title,text,final,"url:"+url,raw,ct)
        return {k:v for k,v in s.items() if k!="text"}

    def connection_test(self,profile_id: str) -> dict:
        p=self.config.profile(profile_id)
        # Small bounded connection probe; never silently change requested reasoning effort.
        if p.get("reasoning_policy")!="highest":p["max_output_tokens"]=min(p["max_output_tokens"],512)
        body=build_request(p,"这是连接测试，请只回答 OK。",[{"role":"user","content":"OK"}],None)
        result=self.adapter.complete(p,self.config.key(p),body,{"review":True})
        return {"transport_ok":True,"visible_text":result.text[:1000],"finish":result.finish,"incomplete":result.incomplete,
                "input_tokens":result.input_tokens,"output_tokens":result.output_tokens,
                "note":"这只测试一次文本调用，可能产生费用；不是完整兼容性认证。未自动测试所有工具/推理/长上下文能力。"}

    def project_export(self,pid: str) -> bytes:
        p=self.store.project(pid);buffer=io.BytesIO()
        with zipfile.ZipFile(buffer,"w",zipfile.ZIP_DEFLATED) as z:
            z.writestr("project.json",json.dumps(p,ensure_ascii=False,indent=2))
            z.writestr("README.txt","研究资料导出，不是可恢复数据库备份。\n不含API密钥、环境变量、厂商续接blob。\n用户导入资料和工具日志仍可能含敏感内容，请审查后再分享。\n")
            sources=self.store.sources(pid,True)
            z.writestr("sources/index.json",json.dumps(sources,ensure_ascii=False,indent=2))
            for s in sources:
                full=self.store.source(pid,s["id"])
                z.writestr("sources/"+s["id"]+".txt",full["text"])
            z.writestr("claims.json",json.dumps(self.store.claims(pid),ensure_ascii=False,indent=2))
            z.writestr('research/objects.json',json.dumps(self.store.objects(pid),ensure_ascii=False,indent=2))
            z.writestr('research/graph.json',json.dumps(self.store.graph(pid),ensure_ascii=False,indent=2))
            for r in self.store.runs(pid):
                clean=self.public_run(r,True)
                z.writestr('runs/'+r['id']+'/research-options.json',json.dumps(self.store.options(r['id']),ensure_ascii=False,indent=2))
                z.writestr('runs/'+r['id']+'/metrics.json',json.dumps(self.store.metrics(r['id']),ensure_ascii=False,indent=2))
                z.writestr("runs/"+r["id"]+"/run.json",json.dumps(clean,ensure_ascii=False,indent=2))
                z.writestr("runs/"+r["id"]+"/report.md",self.report_markdown(r["id"]))
                with self.store.connect() as c:
                    events=[dict(e) for e in c.execute("SELECT * FROM events WHERE run_id=? ORDER BY id",(r["id"],))]
                z.writestr("runs/"+r["id"]+"/events.json",json.dumps(events,ensure_ascii=False,indent=2))
                z.writestr("runs/"+r["id"]+"/calls.json",json.dumps(self.store.call_log(r["id"]),ensure_ascii=False,indent=2))
            for item in self.workspace.files(pid):
                z.write(self.workspace.root(pid)/item["path"],"workspace/"+item["path"])
        return buffer.getvalue()

    def report_markdown(self,rid: str) -> str:
        r=self.store.run(rid)
        text=f"<!-- AOVS export | {now()} | task {rid} | status {r['status']} -->\n\n"+r["report"]
        text+="\n\n---\n## 运行与验证边界\n\n"+"状态："+r["status"]+"。引用检查不等于语义验证；用户接收也不是形式化证明。\n"
        text+=f"\n模型配置：{', '.join(r['profile_ids'])}；调用次数：{r['calls']}；账本Token/保守预留：{r['accounted_tokens']}。\n"
        if r["review"]:text+="\n## 独立模型审查（非事实证明）\n\n"+r["review"]
        if r["report_dependencies"]:
            text+="\n\n## 资料索引\n\n"
            for sid,sha in r["report_dependencies"].items():
                s=self.store.source(r["project_id"],sid)
                text+=f"- {sid}：{s['title']}；来源：{s['uri'] or '用户导入'}；SHA-256：{sha}；当前有效：{bool(s['active'])}\n"
        return text

    def _backup_scratch(self,output_directory: Path,create: bool = False):
        import stat
        from .util import atomic_json,digest,read_bytes_limited
        scratch=self.directory/'.backup-work'
        marker=scratch/'owner.json'
        db=scratch/'research.sqlite3'
        database_files=[db,*[scratch/('research.sqlite3'+suffix) for suffix in ('-journal','-wal','-shm')]]
        identity={'schema':1,'purpose':'aovs-backup-scratch','data_directory':str(self.directory)}
        stem='.aovs-backup-'+digest(str(self.directory))[:16]
        temporary=output_directory/(stem+'.partial')
        archive_marker=output_directory/(stem+'.owner.json')
        if (scratch.is_symlink() or scratch.resolve()!=scratch or output_directory.resolve()!=output_directory or
                output_directory.is_symlink() or any(parent.is_symlink() for parent in output_directory.parents)):
            raise AppError('备份临时目录不能使用符号链接',409)

        def check_owner(owner):
            if owner.is_symlink():raise AppError('备份临时目录标记不能是符号链接',409)
            if owner.exists():
                metadata=owner.lstat()
                if not stat.S_ISREG(metadata.st_mode) or getattr(metadata,'st_file_attributes',0)&0x400:
                    raise AppError('备份临时目录标记必须是普通文件',409)
                try:saved=json.loads(read_bytes_limited(owner,4096,'备份临时目录标记异常'))
                except (OSError,ValueError) as exc:raise AppError('备份临时目录标记无效；保留原文件',409) from exc
                if saved!=identity:raise AppError('备份临时文件不属于当前数据目录；保留原文件',409)
                return True
            return False

        files=[]
        if create:scratch.mkdir(mode=0o700,exist_ok=True)
        if scratch.exists():
            owned=check_owner(marker)
            allowed={marker.name,*[item.name for item in database_files]}
            if any(item.name not in allowed for item in scratch.iterdir()):
                raise AppError('备份临时目录含未知文件；保留原文件',409)
            if not owned and create:
                if any(scratch.iterdir()):raise AppError('备份临时目录缺少所有权标记；保留原文件',409)
                atomic_json(marker,identity);owned=True
            if owned:files.extend(database_files)
        owned_archive=check_owner(archive_marker)
        if not owned_archive and create:
            if temporary.exists() or temporary.is_symlink():
                raise AppError('备份临时文件缺少所有权标记；保留原文件',409)
            atomic_json(archive_marker,identity);owned_archive=True
        if owned_archive:files.append(temporary)
        for item in files:
            if item.is_symlink() or (item.exists() and not item.is_file()):
                raise AppError('备份临时文件类型异常；保留原文件',409)
        # Fixed owned slots bound crash leftovers to one raw DB and one ZIP
        # per output directory. Never recursively delete caller-owned paths.
        for item in files:
            if item.exists():item.unlink()
        return db,temporary,archive_marker,files

    def backup(self,path: Path):
        import copy
        from .util import digest,safe_workspace_path
        path=Path(path).absolute()
        if '..' in path.parts or path.parent.resolve()!=path.parent or any(parent.is_symlink() for parent in path.parents):
            raise AppError('备份输出目录不能包含上级路径或重解析路径',409)
        # Apply the same cross-platform filename rules as imported workspaces:
        # Windows trailing-dot/space aliases, ADS and devices must not bypass
        # protected names even when an archive is prepared on another platform.
        safe_workspace_path(path.parent,path.name)
        protected={'research.sqlite3','research.sqlite3-wal','research.sqlite3-shm','research.sqlite3-journal',
                   'config.json','secrets.json','config-transaction.json','.instance.lock'}
        if path.parent==self.directory and path.name.casefold() in protected:
            raise AppError('备份不能覆盖正在使用的数据或配置文件',409)
        path.parent.mkdir(parents=True,exist_ok=True)
        # Keep the established workspace -> store lock order for approvals and
        # serialize fixed scratch slots, including concurrent manual backups.
        with self.workspace.lock,self.store.lock:
            with self.config.lock:
                self.config._check_ready()
                config=copy.deepcopy(self.config.data)
            stem='.aovs-backup-'+digest(str(self.directory))[:16]
            if path.name.casefold() in {stem+'.partial',stem+'.owner.json'} or path.is_relative_to(self.directory/'.backup-work'):
                raise AppError('备份临时路径不安全；不能覆盖内部文件或使用符号链接目录',409)
            db,temporary,archive_marker,files=self._backup_scratch(path.parent,create=True)
            try:
                self.store.backup(db)
                fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as output:
                    excluded={path.resolve(),temporary.resolve(),archive_marker.resolve()}
                    with zipfile.ZipFile(output,"w",zipfile.ZIP_DEFLATED) as z:
                        z.write(db,"research.sqlite3")
                        z.writestr("config.json",dumps(config))
                        for directory in ('workspaces','acceptance','branches','renders','drafts'):
                            root=self.directory/directory
                            if root.exists():
                                for p in root.rglob('*'):
                                    if (p.is_file() and not p.is_symlink() and
                                            not any(parent.is_symlink() for parent in p.parents) and
                                            p.resolve() not in excluded):
                                        z.write(p,p.relative_to(self.directory).as_posix())
                        settings=self.directory/'runtime'/'settings.json'
                        if settings.exists():z.write(settings,'runtime/settings.json')
                        z.writestr('RESTORE_REQUIRES_REVIEW.json',dumps({'backup_version':'0.4.0','created':now(),'reason':'Restored copies must not duplicate active missions on another host.'}))
                        z.writestr("BACKUP_README.txt","包含研究数据库（可能含提供方续接状态和敏感资料）及工作区、受保护验收、分支、页图与托管草稿。恢复标识会暂停所有托管和普通计划票据，必须先停止原实例，再人工核对恢复授权。\n不包含secrets.json，不包含环境变量密钥。\n恢复到空数据目录，然后重新配置密钥。不要覆盖运行中的数据库。\n")
                    output.flush();os.fsync(output.fileno())
                os.replace(temporary,path)
                if os.name=='posix':
                    parent_fd=os.open(path.parent,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
                    try:os.fsync(parent_fd)
                    finally:os.close(parent_fd)
            finally:
                for item in files:
                    if item.exists() and not item.is_symlink() and item.is_file():item.unlink()
