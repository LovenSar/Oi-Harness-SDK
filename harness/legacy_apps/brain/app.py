#!/usr/bin/env python3
"""AOVS Workbench entrypoint. Python 3.11+, no core third-party dependency."""
from __future__ import annotations
import argparse
import importlib.util
import json
import shutil
import signal
import sys
import threading
import webbrowser
from pathlib import Path

ROOT=Path(__file__).resolve().parent
REPO_ROOT=ROOT.parents[2] if ROOT.parts[-3:]==("harness","legacy_apps","brain") else ROOT.parent
if str(REPO_ROOT) not in sys.path:sys.path.insert(0,str(REPO_ROOT))
SOURCE_ROOT=REPO_ROOT/"harness"/"src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:sys.path.insert(0,str(SOURCE_ROOT))

def _force_utf8_console() -> None:
    # Windows legacy codepage consoles raise charmap UnicodeEncodeError on Chinese
    # output; launcher scripts set PYTHONUTF8=1 but direct `python app.py` does not.
    for stream in (sys.stdout,sys.stderr):
        if stream and stream.encoding and stream.encoding.lower().replace("-","") not in ("utf8","utf8mb4"):
            try:stream.reconfigure(encoding="utf-8",errors="replace")
            except (AttributeError,OSError,ValueError):pass

def main():
    if sys.version_info<(3,11):
        print("需要 Python 3.11 或更新版本。",file=sys.stderr);return 2
    _force_utf8_console()
    parser=argparse.ArgumentParser(description="AOVS 多模型长期研究工作台")
    parser.add_argument("command",nargs="?",choices=["serve","demo","doctor","test","backup","benchmark","probe","seed","research-demo","supervise","mission-create","mission-status","mission-demo","open"],default="serve")
    parser.add_argument("--data",type=Path,default=ROOT/"data",help="独立数据目录")
    parser.add_argument("--runtime",choices=["legacy","core"],default="core",
                        help="显式选择研究任务执行循环；core共用AgentRuntime并记录独立SQLite账本")
    parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--host",choices=['127.0.0.1','0.0.0.0'],default='127.0.0.1')
    parser.add_argument("--public-origin",help='浏览器实际使用的精确来源；Docker端口映射/HTTPS代理需要匹配')
    parser.add_argument("--no-browser",action="store_true")
    parser.add_argument("--output",type=Path)
    parser.add_argument("--spec",type=Path,help="显式托管任务JSON；mission-create需要")
    parser.add_argument("--max-restarts",type=int,default=8)
    parser.add_argument("--heartbeat-timeout",type=int,default=180)
    parser.add_argument('--suite',type=Path,default=ROOT/'examples'/'eval_tasks.json')
    parser.add_argument('--profiles',default='demo',help='逗号分隔模型配置ID')
    parser.add_argument('--baselines',default='B0,B1,B2,B3,B4,B5')
    parser.add_argument('--split',choices=['train','calibration','test'],default='test')
    parser.add_argument('--repeats',type=int,default=1)
    parser.add_argument('--max-calls',type=int,default=14)
    parser.add_argument('--max-budget',type=int,default=500000)
    parser.add_argument('--live',action='store_true',help='明确允许真实模型计费调用')
    parser.add_argument('--project',help='项目ID；probe/seed未提供时新建项目')
    parser.add_argument('--policy-id',help='评测当前项目的一个候选配置；使用B5单组而非混合基线')
    args=parser.parse_args()
    if args.command=="open":
        try:
            value=json.loads((args.data/"runtime"/"local-access.json").read_text("utf-8"))
            print("打开本机工作台；令牌不输出到日志。")
            webbrowser.open(value['url']);return 0
        except (OSError,ValueError,KeyError) as exc:print("先启动服务：",exc,file=sys.stderr);return 1
    if args.command=="supervise":
        from aovs.supervisor import supervise
        from aovs.util import AppError
        try:return supervise(ROOT,args.data,args.port,args.max_restarts,args.heartbeat_timeout)
        except (AppError,OSError) as exc:print("守护启动失败：",exc,file=sys.stderr);return 1
    if args.command=="mission-status":
        # Read-only query: do NOT instantiate Workbench and run crash recovery.
        import sqlite3
        try:
            db=sqlite3.connect((args.data/"research.sqlite3").resolve().as_uri()+"?mode=ro",uri=True);db.row_factory=sqlite3.Row
            with db:
                rows=[dict(x) for x in db.execute("SELECT id,project_id,state,rounds,calls,reserved_tokens,reserved_usd,deadline,next_at,last_reason FROM missions ORDER BY created DESC")]
            db.close();print(json.dumps(rows,ensure_ascii=False,indent=2));return 0
        except sqlite3.Error as exc:print("尚无托管数据库或读取失败：",exc,file=sys.stderr);return 1
    if args.command=="test":
        import unittest
        result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(str(ROOT/"tests")))
        return 0 if result.wasSuccessful() else 1
    if args.command=="doctor":
        import sqlite3
        print(json.dumps({"python":sys.version,"platform":sys.platform,"sqlite":sqlite3.sqlite_version,
            "pdf_text_optional":bool(importlib.util.find_spec("pypdf")),"pdf_render_optional":bool(importlib.util.find_spec("pypdfium2")),"docker_executable":shutil.which("docker"),
            "data_directory":str(args.data.resolve()),"network_or_real_model_tests_performed":False},ensure_ascii=False,indent=2));return 0
    from aovs.service import Workbench
    from aovs.util import AppError
    try:service=Workbench(args.data,runtime_mode=args.runtime)
    except (AppError,OSError) as exc:
        print("启动失败:",exc,file=sys.stderr);return 1
    try:
        if args.command=='mission-create':
            if not args.project or not args.spec:parser.error('mission-create 需要 --project 和 --spec；服务器运行时请使用界面创建')
            spec=json.loads(args.spec.read_text('utf-8'))
            print(json.dumps(service.missions.create(args.project,spec),ensure_ascii=False,indent=2));return 0
        if args.command=='mission-demo':
            import time
            p=service.store.create_project('无人值守离线演示','固定脚本，非真实模型；只读，不自动确认结论',False)
            service.store.add_source(p['id'],'离线演示资料','长期研究需保留原文。\n没有调用真实模型。\n结果待人工核查。','demo:mission')
            m=service.missions.create(p['id'],{'goal':'研究信息保真与长期恢复，只使用本地材料。','policy':{'max_rounds':2,'interval_seconds':1,'min_call_interval_seconds':0,'reviewer':'demo','total_max_calls':40}})
            end=time.monotonic()+60
            while time.monotonic()<end:
                service.missions.tick();m=service.missions.get(m['id'])
                if m['state'] in {'completed','attention','exhausted','expired'}:break
                time.sleep(.05)
            result={'mission':m,'runs':[service.public_run(service.store.run(x['run_id']),False) for x in service.missions.status()['missions'][0]['runs']],
                    'real_provider_calls':0,'fixture_only':True}
            if args.output:
                from aovs.util import atomic_json
                atomic_json(args.output,result)
            print(json.dumps(result,ensure_ascii=False,indent=2));return 0 if m['state']=='completed' else 1
        if args.command=='benchmark':
            from aovs.experiments import run_suite
            override=None
            if args.policy_id:
                if not args.project:parser.error('--policy-id 需要 --project')
                policy=service.store.object(args.project,args.policy_id)
                if policy['kind']!='policy':raise AppError('不是策略')
                override=policy['body']['options']
            output=args.output or ROOT/'evaluation.json'
            result=run_suite(service,args.suite,output,args.profiles.split(','),['B5'] if override else args.baselines.split(','),args.split,args.repeats,args.live,args.max_calls,args.max_budget,override)
            print(json.dumps({'path':str(output.resolve()),'result_kind':result['result_kind'],'summaries':result['summaries']},ensure_ascii=False,indent=2));return 0
        if args.command in {'probe','seed'}:
            pid=args.project or service.store.create_project('兼容探测' if args.command=='probe' else '历史研究档案')['id']
            if args.command=='probe':
                from aovs.capabilities import probe
                if not args.live and service.config.profile(args.profiles)['protocol']!='mock':raise AppError('真实接口探测需要 --live，会消耗自己的额度')
                result=probe(service,pid,args.profiles)
            else:result=service.seed_previous(pid)
            print(json.dumps({'project_id':pid,'result':result},ensure_ascii=False,indent=2));return 0
        if args.command in {"demo","research-demo"}:
            result=service.research_demo() if args.command=="research-demo" else service.demo();run=service.engine.wait(result["run"]["id"])
            print("离线演示，不是真实模型推理。")
            print(json.dumps({"project_id":run["project_id"],"run_id":run["id"],"status":run["status"],"calls":run["calls"],"error":run["error"]},ensure_ascii=False,indent=2))
            print(run["report"])
            return 0 if run["status"]=="needs_review" else 1
        if args.command=="backup":
            if not args.output:parser.error("backup 需要 --output backup.zip")
            service.backup(args.output)
            print("已备份至",args.output.resolve(),"；不包含API密钥。")
            return 0
        from aovs.server import Server
        container_mode=__import__('os').environ.get('AOVS_CONTAINER')=='1'
        container_stop=threading.Event()
        fixed_token=None
        if container_mode:
            from aovs.container_runtime import prepare_container,load_access_token
            prepare_container(service)
            fixed_token=load_access_token(service.directory)
        try:server=Server(service,args.port,token=fixed_token,host=args.host,public_origin=args.public_origin)
        except OSError as exc:
            print("无法绑定本机端口；可以指定 --port 8766:",exc,file=sys.stderr);return 1
        address=server.origin+"/#token="+server.token
        print("\nAOVS Research Workbench 0.4.0 · 单用户研究服务\n")
        if container_mode:print('取得管理地址：docker compose exec workbench python deployment/access.py',flush=True)
        else:print("打开：",address)
        print("数据：",args.data.resolve())
        print("监听："+args.host+"。令牌有管理权；Compose默认仅映射宿主127.0.0.1。Ctrl+C退出。")
        print("暂停为协作式：在途模型请求可持续至返回/超时，并可能计费。\n",flush=True)
        from aovs.util import atomic_json
        atomic_json(args.data/"runtime"/"local-access.json",{'url':address,'pid':__import__('os').getpid()})
        if container_mode:
            from aovs.container_runtime import watchdog
            threading.Thread(target=watchdog,args=(service,container_stop),daemon=True).start()
        # SIGTERM is a cooperative shutdown; the outer supervisor may terminate after a grace period.
        def stop_server(*_):
            container_stop.set()
            threading.Thread(target=server.shutdown,daemon=True).start()
        signal.signal(signal.SIGTERM,stop_server)
        if not args.no_browser:threading.Timer(.6,lambda:webbrowser.open(address)).start()
        try:server.serve_forever(poll_interval=.3)
        except KeyboardInterrupt:print("\n正在停止调度；等待有界在途请求收尾。",flush=True)
        finally:
            container_stop.set()
            server.server_close()
        return 0
    except (AppError,ValueError,OSError) as exc:
        print('操作未完成：'+service.config.redact(str(exc)),file=sys.stderr);return 1
    finally:service.close()

if __name__=="__main__":raise SystemExit(main())
