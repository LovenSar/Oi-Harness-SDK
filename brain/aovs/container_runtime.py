"""Docker bootstrap, durable restart circuit, in-process watchdog.
No host Docker socket and no hidden model call at startup.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path

from .util import AppError, atomic_json


def load_access_token(directory):
    path=Path(directory)/'runtime'/'access-token.json'
    if path.exists():
        try:token=json.loads(path.read_text('utf-8'))['token']
        except Exception as exc:raise AppError('管理令牌记录损坏；请核对备份，不自动轮换') from exc
        if not isinstance(token,str) or len(token)<32:raise AppError('管理令牌记录无效')
        return token
    token=secrets.token_urlsafe(40);atomic_json(path,{'token':token});return token

def prepare_container(service):
    # Import only absent profile IDs. Never silently change an existing grant.
    filename=os.environ.get('AOVS_PROFILES_FILE','')
    if filename:
        try:profiles=json.loads(Path(filename).read_text('utf-8'))
        except (OSError,ValueError) as exc:raise AppError('无法读取AOVS_PROFILES_FILE') from exc
        if not isinstance(profiles,list):raise AppError('模型初始化文件必须是数组')
        for p in profiles:
            if not isinstance(p,dict) or 'id' not in p:raise AppError('模型初始化条目无效')
            if p['id'] not in service.config.data['profiles']:service.config.save_profile(p)
    path=service.directory/'runtime'/'container-starts.json';now=time.time()
    if path.exists():
        try:old=json.loads(path.read_text('utf-8'));starts=old['starts']
        except Exception as exc:raise AppError('容器启动计数损坏，请检查，不能静默清零') from exc
    else:starts=[]
    starts=[float(t) for t in starts if now-3600<float(t)<=now]+[now]
    atomic_json(path,{'starts':starts[-100:],'note':'user restarts also count; persistent circuit stops missions, not dashboard'})
    if len(starts)>=8:
        with service.store.transaction() as c:
            c.execute("UPDATE missions SET state='paused',last_reason='容器小时重启次数达到保护阈值；检查后手动恢复',updated=? WHERE state IN ('scheduled','running','retry_wait','cooldown')",(now,))
        for project in service.store.projects():
            for obj in service.store.objects(project['id'],'ticket'):
                if obj['status'] in {'scheduled','running','launching'}:
                    service.store.put_object(project['id'],'ticket',{**obj['body'],'attention_reason':'container restart circuit'},status='attention',oid=obj['id'])
        service.missions.alert(None,'warning','container_restart_circuit','重复重启保护：自动任务已暂停；Web界面仍可用，不清除账本。')

def watchdog(service,stop,exit_fn=os._exit,clock=time.time):
    # Network model calls run elsewhere; healthy long inference is NOT a stale scheduler.
    while not stop.wait(5):
        stale=clock()-service.missions.last_success>300
        if stale or service.missions.restart_requested:
            reason='scheduler_heartbeat_stale' if stale else 'request_stalled'
            try:
                atomic_json(service.directory/'runtime'/'container-exit.json',{'time':clock(),'reason':reason,'unknown_requests_may_be_billed':True})
            except (OSError,ValueError):
                # Disk exhaustion is itself a reason recovery must remain available.
                # Persisted in-flight calls are already reconciled on startup.
                pass
            finally:
                # An abrupt exit is intentional: recovery reconciles persisted in-flight calls.
                # Compose restarts exits; its healthcheck alone does not restart containers.
                exit_fn(75)
            return
