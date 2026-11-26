"""Visible local process supervisor. No scheduled task/service is installed implicitly."""
from __future__ import annotations
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from logging.handlers import RotatingFileHandler
from .service import DataLock
from .util import AppError, atomic_json


def supervise(root: Path, directory: Path, port=8765, max_restarts=8, heartbeat_timeout=180):
    if not 1<=max_restarts<=50 or not 30<=heartbeat_timeout<=3600:
        raise AppError('重启上限须1—50，心跳超时须30—3600秒')
    directory=directory.resolve();runtime=directory/'runtime';runtime.mkdir(parents=True,exist_ok=True)
    lock=DataLock(runtime/'supervisor-lock')
    logger=logging.getLogger('aovs.supervisor');logger.setLevel(logging.INFO);logger.propagate=False
    handler=RotatingFileHandler(runtime/'supervisor.log',maxBytes=2*1024*1024,backupCount=3,encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'));logger.addHandler(handler)
    stop=threading.Event();child=None;state_path=runtime/'supervisor-state.json'
    old_handlers={}
    def stopping(*_):stop.set()
    for sig in (signal.SIGINT,signal.SIGTERM):
        old_handlers[sig]=signal.signal(sig,stopping)
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def load_state():
        if not state_path.exists():return {'restarts':[]}
        try:
            state=json.loads(state_path.read_text('utf-8'))
            if not isinstance(state.get('restarts'),list):raise ValueError('restarts')
            return state
        except (OSError,ValueError):raise AppError('supervisor-state.json 无法读取；保守停止，请核对而不是重置重启额度')
    def terminate(proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill();proc.wait(timeout=15)
                logger.warning('Forced process stop; provider requests can remain billed/unknown. No remote rollback was claimed.')
    try:
        state=load_state();consecutive=0
        print('AOVS 0.4.0 本地守护模式。Ctrl+C停止；不自动安装系统服务。',flush=True)
        print('本地入口保存于 '+str(runtime/'local-access.json')+'；可另运行 python app.py open。',flush=True)
        while not stop.is_set():
            now=time.time();state['restarts']=[float(t) for t in state['restarts'] if now-3600<float(t)]
            if len(state['restarts'])>=max_restarts:
                logger.error('Hourly restart limit reached; operator action required.')
                print('达到小时重启上限，已停止。查看 runtime/supervisor.log。',flush=True)
                return 75
            cmd=[sys.executable,'-u',str(root/'app.py'),'serve','--data',str(directory),'--port',str(port),'--no-browser']
            env={**os.environ,'PYTHONUTF8':'1','PYTHONUNBUFFERED':'1','AOVS_SUPERVISED':'1'}
            child=subprocess.Popen(cmd,cwd=root,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace')
            born=time.time();state.update(child_pid=child.pid,supervisor_pid=os.getpid(),started=born,status='running')
            atomic_json(state_path,state);logger.info('Started child pid=%s',child.pid)
            def pump(proc):
                for line in proc.stdout:
                    # Access token is kept in owner-only local-access.json, not a rotated log.
                    safe='[local access URL omitted]' if '#token=' in line else line.rstrip()
                    logger.info('child: %s',safe)
            reader=threading.Thread(target=pump,args=(child,),daemon=True);reader.start()
            reason='child exited';health_failures=0
            while not stop.wait(2):
                if child.poll() is not None:break
                age=time.time()-born
                heartbeat=None
                try:
                    heartbeat=json.loads((runtime/'heartbeat.json').read_text('utf-8'))
                    if heartbeat.get('pid')!=child.pid:heartbeat=None
                except (OSError,ValueError):pass
                if heartbeat and heartbeat.get('restart_requested'):
                    reason='worker requested restart after a stalled request';break
                if age>heartbeat_timeout:
                    if not heartbeat or time.time()-heartbeat['updated_epoch']>heartbeat_timeout or time.time()-heartbeat['scheduler_last_success']>heartbeat_timeout:
                        reason='scheduler heartbeat stale';break
                    try:
                        with opener.open(f'http://127.0.0.1:{port}/health',timeout=4) as response:
                            if json.load(response).get('status')!='ok':raise ValueError('health')
                        health_failures=0
                    except Exception:health_failures+=1
                    if health_failures>=3:reason='HTTP health failed three times';break
            code=child.poll()
            if stop.is_set():
                terminate(child);state['status']='stopped_by_user';atomic_json(state_path,state);return 0
            if code==0:
                state['status']='normal_child_exit';atomic_json(state_path,state);return 0
            terminate(child);reader.join(timeout=2)
            state['restarts'].append(time.time());state.update(status='backoff',last_reason=reason,last_exit_code=child.returncode)
            atomic_json(state_path,state)
            if time.time()-born>300:consecutive=0
            consecutive+=1
            delay=min(60,2**min(consecutive,6))
            logger.warning('Restart reason=%s exit=%s delay=%ss',reason,child.returncode,delay)
            if stop.wait(delay):return 0
        return 0
    finally:
        terminate(child)
        for sig,h in old_handlers.items():signal.signal(sig,h)
        for h in list(logger.handlers):h.close();logger.removeHandler(h)
        lock.close()
