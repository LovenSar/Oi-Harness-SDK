from __future__ import annotations
import hmac
import io
import json
import mimetypes
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from . import __version__
from .config import validate_profile
from .http_transport import DeadlineReader as _DeadlineReader
from .util import AppError,dumps

def flag(body, name, default=False):
    value=body.get(name, default)
    if type(value) is not bool:
        raise AppError(name+" 必须为 JSON 布尔值 true/false")
    return value

class Server(ThreadingHTTPServer):
    # server_close must drain writers before Workbench.close releases its lock.
    daemon_threads=False
    allow_reuse_address=False
    max_connections=64
    header_timeout=15
    body_timeout=30
    response_timeout=15
    def __init__(self,service,port=8765,token=None,host="127.0.0.1",public_origin=None):
        self.service=service
        self.connection_slots=threading.BoundedSemaphore(self.max_connections)

        self.token=token or secrets.token_urlsafe(32)
        if host not in {'127.0.0.1','0.0.0.0'}:raise AppError('监听地址只能为127.0.0.1或容器内0.0.0.0')
        if public_origin:
            u=urlsplit(public_origin)
            if u.scheme not in {'http','https'} or not u.hostname or u.username or u.password or u.path not in {'','/'} or u.query or u.fragment:raise AppError('public-origin 必须是精确的HTTP(S)来源，无路径/凭据')
            try:_=u.port
            except ValueError:raise AppError('public-origin 端口无效')
        # POSIX SO_REUSEADDR permits restart after TIME_WAIT, not SO_REUSEPORT.
        # Windows keeps the conservative default; data-dir lock remains mandatory.
        self.allow_reuse_address=(os.name!="nt")
        super().__init__((host,port),Handler)
        self.port=self.server_address[1]
        self.origin=public_origin.rstrip("/") if public_origin else f"http://127.0.0.1:{self.port}"
        self.allowed_hosts={f"127.0.0.1:{self.port}",f"localhost:{self.port}"}
        self.allowed_hosts.add(urlsplit(self.origin).netloc)
        self.allowed_origins={self.origin,f"http://localhost:{self.port}",f"http://127.0.0.1:{self.port}"}
        service.tickets.start()
        service.missions.start()

    def process_request(self,request,client_address):
        request.settimeout(self.header_timeout)
        if not self.connection_slots.acquire(blocking=False):
            self.shutdown_request(request);return
        try:super().process_request(request,client_address)
        except BaseException:
            self.connection_slots.release();raise

    def process_request_thread(self,request,client_address):
        try:super().process_request_thread(request,client_address)
        finally:self.connection_slots.release()


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version="HTTP/1.1"
    server_version=f"AOVSLocal/{__version__}"

    def setup(self):
        super().setup()
        self.rfile.close()
        self._input=_DeadlineReader(self.connection,self.server.header_timeout)
        self.rfile=io.BufferedReader(self._input)

    def log_message(self,fmt,*args):
        # Never log query strings, API keys or the local access token.
        pass

    def _guard(self,api=False):
        if self.headers.get("Host","") not in self.server.allowed_hosts:
            raise AppError("无效Host；仅允许本机访问",403)
        origin=self.headers.get("Origin")
        if origin and origin not in self.server.allowed_origins:
            raise AppError("跨站请求被拒绝",403)
        if api and not hmac.compare_digest(self.headers.get("X-AOVS-Token", ""),self.server.token):
            raise AppError("本地访问令牌无效。请使用启动窗口中的完整地址打开页面。",401)

    def _send(self,status,data,content_type="application/json; charset=utf-8",filename=None):
        if not isinstance(data,bytes):data=dumps(data).encode("utf-8")
        self.connection.settimeout(self.server.response_timeout)
        self.send_response(status)
        self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("Connection","close")
        self.close_connection=True
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if filename:self.send_header("Content-Disposition",f'attachment; filename="{filename}"')
        self.end_headers()
        try:self.wfile.write(data)
        except (BrokenPipeError,ConnectionResetError):pass

    def _error(self,exc):
        if isinstance(exc,AppError):status,code=exc.status,exc.code
        else:status,code=500,"internal"
        msg=self.server.service.config.redact(str(exc))
        self._send(status,{"error":msg,"code":code})

    def do_OPTIONS(self):
        self._send(405,{"error":"跨域调用不受支持"})

    def do_GET(self):
        try:
            parsed=urlsplit(self.path);path=parsed.path;q=parse_qs(parsed.query)
            self._guard(path.startswith("/api/"))
            s=self.server.service
            parts=path.strip("/").split("/")
            if path=="/health":return self._send(200,{"status":"ok","version":__version__})
            if path in {"/","/app.js","/style.css","/lab","/lab.js","/lab.css"}:
                file=Path(__file__).parent/"static"/({"/":"index.html","/lab":"lab.html"}.get(path,path[1:]))
                return self._send(200,file.read_bytes(),{"/":"text/html; charset=utf-8","/app.js":"text/javascript; charset=utf-8","/style.css":"text/css; charset=utf-8","/lab":"text/html; charset=utf-8","/lab.js":"text/javascript; charset=utf-8","/lab.css":"text/css; charset=utf-8"}[path])
            if path=="/api/autonomy":return self._send(200,s.missions.status())
            if path=="/api/run-requests":
                request_id=q.get("request_id",[""])[0]
                run=s.store.run_for_request(request_id)
                if run is None:raise AppError("请求标识不存在",404,"request_not_found")
                body=s.public_run(run,True)
                from agent_runtime.request_status import from_research_run
                body["request_status"]=from_research_run(request_id, run).to_dict()
                return self._send(200,body)
            if path in {"/autonomy","/autonomy.js","/autonomy.css"}:
                file=Path(__file__).parent/"static"/("autonomy.html" if path=="/autonomy" else path[1:])
                return self._send(200,file.read_bytes(),"text/html; charset=utf-8" if path=="/autonomy" else "text/javascript; charset=utf-8" if path.endswith('.js') else "text/css; charset=utf-8")
            if path=="/api/bootstrap":return self._send(200,{"version":__version__,"config":s.config.public(),"projects":s.store.projects(),"capabilities":{"pdf":__import__('importlib.util',fromlist=['find_spec']).find_spec('pypdf') is not None,"docker":bool(__import__('shutil').which('docker')) or os.getenv('AOVS_EXECUTION_GATEWAY')=='1',"execution_gateway":os.getenv('AOVS_EXECUTION_GATEWAY')=='1'}})
            if path=="/api/projects":return self._send(200,{"projects":s.store.projects()})
            if len(parts)>=3 and parts[:2]==["api","projects"]:
                pid=parts[2]
                if len(parts)==4 and parts[3]=='research':
                    from .lab_api import get_lab
                    return self._send(200,get_lab(s,pid))
                if len(parts)==5 and parts[3]=='page':
                    import re
                    handle=parts[4]
                    if not re.fullmatch(r'S[0-9a-f]{12}-p[0-9]{1,4}\.png',handle):raise AppError('页图名无效')
                    s.store.source(pid,handle.split('-p')[0]);p=s.directory/'renders'/pid/handle
                    if not p.is_file() or p.is_symlink():raise AppError('页图不存在',404)
                    return self._send(200,p.read_bytes(),'image/png')
                if len(parts)==3:return self._send(200,{"project":s.store.project(pid),**s.store.run_summaries(pid),"sources":s.store.sources(pid),"claims":s.store.claims(pid),"approvals":s.store.approvals(pid),"files":s.workspace.files(pid)})
                if len(parts)==4 and parts[3]=='runs':
                    return self._send(200,s.store.run_summaries(pid,int(q.get('limit',['50'])[0]),q.get('before',[None])[0]))
                if len(parts)==4 and parts[3]=="export":return self._send(200,s.project_export(pid),"application/zip",pid+"-research.zip")
                if len(parts)==4 and parts[3]=="files":return self._send(200,s.workspace.read(pid,q.get("path",[""])[0],int(q.get("start",[1])[0]),120))
                if len(parts)==5 and parts[3]=="sources":return self._send(200,s.store.read_source(pid,parts[4],int(q.get("start",[1])[0]),120))
            if len(parts)>=3 and parts[:2]==["api","runs"]:
                rid=parts[2]
                if len(parts)==4 and parts[3]=='research':
                    from .lab_api import get_run_lab
                    return self._send(200,get_run_lab(s,rid))
                if len(parts)==3:
                    r=s.store.run(rid)
                    with s.store.connect() as c:
                        rows=c.execute("SELECT * FROM events WHERE run_id=? ORDER BY id DESC LIMIT 150",(rid,)).fetchall()
                    events=[]
                    for row in reversed(rows):
                        d=dict(row);d["data"]=json.loads(d["data"]);events.append(d)
                    return self._send(200,{"run":s.public_run(r,True),"events":events,"calls":s.store.call_log(rid)})
                if len(parts)==4 and parts[3]=="events":return self._send(200,{"events":s.store.events(rid,int(q.get("after",[0])[0]))})
                if len(parts)==4 and parts[3]=="report":return self._send(200,s.report_markdown(rid).encode(),"text/markdown; charset=utf-8",rid+"-report.md")
            raise AppError("路径不存在",404)
        except (ValueError,KeyError) as exc:self._error(AppError("请求字段无效: "+str(exc)))
        except Exception as exc:self._error(exc)

    def do_POST(self):
        try:
            if self.headers.get('Transfer-Encoding'):raise AppError('不支持分块请求',400)
            try:length=int(self.headers.get("Content-Length","0"))
            except ValueError:raise AppError('Content-Length 无效',400)
            if length<=0 or length>16*1024*1024:raise AppError("请求体为空或超过16MB",413)
            self._input.deadline=time.monotonic()+self.server.body_timeout
            # Drain the bounded body before responding; closing with unread TCP data
            # can reset the socket and discard the authorization error on Windows.
            raw=self.rfile.read(length)
            if len(raw)!=length:raise AppError('请求体未完整传输',400)
            self._guard(True)
            if self.headers.get_content_type()!="application/json":raise AppError("只接受 application/json",415)
            body=json.loads(raw)
            if not isinstance(body,dict):raise AppError("请求体必须为对象")
            path=urlsplit(self.path).path;parts=path.strip("/").split("/")
            s=self.server.service
            if len(parts)==4 and parts[:2]==["api","missions"]:
                return self._send(200,s.missions.action(parts[2],parts[3]))
            if len(parts)==4 and parts[:2]==["api","projects"] and parts[3]=="missions":
                return self._send(201,s.missions.create(parts[2],body))
            if path=="/api/research-demo":return self._send(201,s.research_demo())
            if path=="/api/demo":return self._send(201,s.demo())
            if path=="/api/projects":
                return self._send(201,s.store.create_project(body["title"],body.get("constraints",""),flag(body,"allow_network")))
            if path=="/api/profiles":
                p=s.config.save_profile(body["profile"],body.get("api_key"),flag(body,"persist_key"))
                return self._send(200,{"saved":p["id"],"config":s.config.public()})
            if path=="/api/profiles/test":return self._send(200,s.connection_test(body["profile_id"]))
            if path=="/api/profiles/models":
                p=validate_profile(body["profile"]) if "profile" in body else s.config.profile(body["profile_id"])
                key=body.get("api_key") or s.config.key(p)
                return self._send(200,{"models":s.adapter.models(p,key)})
            if path=="/api/profiles/forget":
                s.config.forget_key(body["profile_id"]);return self._send(200,{"forgotten":True})
            if path=="/api/search/settings":
                s.config.save_search(body["provider"],body.get("api_key_env","TAVILY_API_KEY"),body.get("api_key",""),flag(body,"persist_key"))
                return self._send(200,{"saved":True})
            if len(parts)>=3 and parts[:2]==["api","projects"]:
                pid=parts[2]
                if len(parts)==5 and parts[3]=='research':
                    from .lab_api import post_lab
                    return self._send(200,post_lab(s,pid,parts[4],body))
                if len(parts)==3:return self._send(200,s.store.update_project(pid,body["title"],body.get("constraints",""),flag(body,"allow_network")))
                if len(parts)==4 and parts[3]=="sources":return self._send(201,s.import_file(pid,body))
                if len(parts)==4 and parts[3]=="fetch":return self._send(201,s.import_url(pid,body["url"]))
                if len(parts)==4 and parts[3]=="seed":return self._send(201,s.seed_previous(pid))
                if len(parts)==4 and parts[3]=="runs":
                    r=s.engine.create(pid,body["goal"],body["profiles"],body.get("reviewer",""),body.get("rotate_every",4),body.get("max_calls",20),body.get("max_budget",400000),body.get("max_seconds",7200),body.get("options"),body.get("request_id"))
                    return self._send(201,s.public_run(r))
                if len(parts)==5 and parts[3]=="claims":
                    s.store.decide_claim(pid,parts[4],flag(body,"accept"));return self._send(200,{"saved":True})
            if len(parts)==4 and parts[:2]==["api","runs"]:
                rid=parts[2];action=parts[3]
                if action in {"pause","cancel"}:
                    s.engine.pause(rid,action=="cancel");return self._send(200,{"requested":True})
                if action=="resume":return self._send(200,s.public_run(s.engine.resume(rid,body.get("profile_id",""),body.get("note",""),body.get("max_calls"),body.get("max_budget"),body.get("max_seconds"))))
                if action=="reconcile":
                    run=s.engine.reconcile(rid,body.get("operation_id",""),body.get("outcome",""),
                                           body.get("evidence",""),body.get("confirmed"))
                    return self._send(200,s.public_run(run))
                if action=="accept":
                    s.engine.accept_report(rid)
                    return self._send(200,{"accepted":True})
            if len(parts)==3 and parts[:2]==["api","approvals"]:
                return self._send(200,s.workspace.decide(parts[2],flag(body,"accept")))
            raise AppError("路径不存在",404)
        except TimeoutError:self._error(AppError('请求读取超时',408,'timeout'))
        except (ValueError,KeyError,TypeError) as exc:self._error(AppError("请求字段无效: "+str(exc)))
        except Exception as exc:self._error(exc)
