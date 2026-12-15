#!/usr/bin/env python3
"""Offline process-crash recovery exercise; never uses Docker or external APIs.

Each child is killed only after it signals a specific persistence boundary.
This verifies process death, not physical power loss or storage-controller caches.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
SCENARIOS=('atomic_before_replace','atomic_after_replace','budget_reserved',
           'receipt_before_harvest','harvest_before_job_save','state_lock',
           'config_after_secret_commit','backup_after_snapshot')


def environment(workspace):
    env={key:value for key,value in os.environ.items()
         if not key.startswith(('CORTEX_','CTFY_','LLM_','OPENAI_','AOVS_','RESEARCH_'))}
    env.update(PYTHONPATH=os.pathsep.join([str(ROOT / "harness" / "src"), str(ROOT)]),PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',
               CORTEX_STATE_DIR=str(workspace/'state'),CORTEX_RUNS_DIR=str(workspace/'runs'),
               CORTEX_DAILY_MODEL_CALLS='1')
    return env


def child(scenario,workspace):
    sys.path.insert(0,str(ROOT))
    sys.path.insert(0,str(ROOT / "harness" / "src"))
    from oi_core.storage.atomic import StateLock,atomic_json
    def pause():
        (workspace/'ready').write_text(scenario,encoding='utf-8')
        while True:time.sleep(1)
    if scenario.startswith('atomic_'):
        original=os.replace
        def replace(source,target):
            if scenario=='atomic_before_replace':pause()
            original(source,target)
            pause()
        os.replace=replace
        atomic_json(workspace/'state.json',{'generation':'new','payload':'x'*100000})
    elif scenario=='budget_reserved':
        from agent_broker import AgentBroker
        AgentBroker(workspace/'ledger.json').reserve_daily_call()
        pause()
    elif scenario=='state_lock':
        lock=StateLock(workspace/'dispatcher.lock')
        try:pause()
        finally:lock.close()
    elif scenario=='config_after_secret_commit':
        from brain.aovs import config
        current=config.Config(workspace/'config')
        profile={**config.DEFAULT_PROFILE,'id':'fixture','protocol':'chat','api_key_env':'',
                 'base_url':'https://old.example.invalid/v1'}
        current.save_profile(profile,'old-offline-fixture-key',True)
        original=config.atomic_json
        def write(path,value):
            original(path,value)
            if path==current.secret_path:pause()
        config.atomic_json=write
        current.save_profile({**profile,'base_url':'https://new.example.invalid/v1'},'new-offline-fixture-key',True)
    elif scenario=='backup_after_snapshot':
        import hashlib
        from brain.aovs.service import Workbench
        service=Workbench(workspace/'backup-data')
        archive=service.directory/'auto_backups'/'previous.zip'
        service.backup(archive)
        (workspace/'previous-sha').write_text(hashlib.sha256(archive.read_bytes()).hexdigest(),'utf-8')
        original=service.store.backup
        def snapshot(path):
            original(path)
            pause()
        service.store.backup=snapshot
        service.backup(archive)
    else:
        import gateway as gw
        from adapters.ctf.cortex import Cortex
        from adapters.ctf.platform_receipts import record_submission
        gw.STATE_DIR.mkdir(parents=True,exist_ok=True)
        gw.RUNS_DIR.mkdir(parents=True,exist_ok=True)
        gw.cx=Cortex(gw.DB_PATH)
        meta={'questions':[{'id':'flag'}],'category':'misc','tags':[]}
        iid=gw.cx.open_intent('CRASH',0,50,'fixture')
        gw.cx.claim(iid)
        run=gw.RUNS_DIR/'CRASH'/'job-crash'
        run.mkdir(parents=True)
        job={'id':'job-crash','challenge_id':'CRASH','intent_id':iid,'meta':meta,
             'state':'running','tier':0,'timeout':300,'run_dir':str(run)}
        gw.jobs={job['id']:job}
        gw.save_jobs()
        result=record_submission(gw.RUNS_DIR/'.verified'/'job-crash.json','flag',
                                 'FLAG{crash_fixture}',{'correct':True},{'flag'})
        if scenario=='harvest_before_job_save':
            gw.cx.harvest(str(run),'CRASH',meta,iid,result)
        pause()


def check(scenario,workspace):
    sys.path.insert(0,str(ROOT))
    sys.path.insert(0,str(ROOT / "harness" / "src"))
    from oi_core.storage.atomic import StateLock,read_artifact
    if scenario.startswith('atomic_'):
        expected='old' if scenario=='atomic_before_replace' else 'new'
        if read_artifact(workspace/'state.json')['generation']!=expected:
            raise RuntimeError('Atomic state did not retain the expected complete generation')
        return {'generation':expected}
    if scenario=='budget_reserved':
        from agent_broker import AgentBroker,BrokerError
        try:AgentBroker(workspace/'ledger.json').reserve_daily_call()
        except BrokerError as exc:
            if exc.status!=429:raise
        else:raise RuntimeError('Restart reset the reserved model-call budget')
        if read_artifact(workspace/'ledger.json')['calls']!=1:
            raise RuntimeError('Rejected retry mutated the budget ledger')
        return {'reserved_calls':1,'retry_blocked':True}
    if scenario=='state_lock':
        StateLock(workspace/'dispatcher.lock').close()
        return {'new_owner_acquired':True}
    if scenario=='config_after_secret_commit':
        from brain.aovs.config import Config
        recovered=Config(workspace/'config')
        profile=recovered.profile('fixture')
        if (profile['base_url']!='https://new.example.invalid/v1'
                or recovered.key(profile)!='new-offline-fixture-key'
                or recovered.transaction_path.exists()):
            raise RuntimeError('Configuration pair was not recovered together')
        return {'connection_generation':'new','credential_generation':'new','pending_transaction':False}
    if scenario=='backup_after_snapshot':
        import hashlib
        import zipfile
        from brain.aovs.service import Workbench
        service=Workbench(workspace/'backup-data')
        try:
            archive=service.directory/'auto_backups'/'previous.zip'
            if hashlib.sha256(archive.read_bytes()).hexdigest()!=(workspace/'previous-sha').read_text('utf-8'):
                raise RuntimeError('Interrupted backup replaced the previous archive')
            with zipfile.ZipFile(archive) as saved:
                if saved.testzip() is not None:raise RuntimeError('Previous backup is not complete')
            if ((service.directory/'.backup-work'/'research.sqlite3').exists()
                    or list(archive.parent.glob('.aovs-backup-*.partial'))):
                raise RuntimeError('Interrupted backup scratch was not reclaimed on startup')
            return {'previous_archive_preserved':True,'startup_scratch_reclaimed':True}
        finally:service.close()
    import gateway as gw
    from adapters.ctf.cortex import Cortex
    gw.cx=Cortex(gw.DB_PATH)
    try:
        gw.load_jobs()
        gw.reconcile()
        if gw.jobs['job-crash']['state']!='done' or gw.queue:
            raise RuntimeError('Accepted receipt was lost or queued for another execution')
        facts=gw.cx.conn.execute("SELECT COUNT(*) FROM cortex_fact WHERE type='flag_submitted'").fetchone()[0]
        if facts!=1 or len(gw.cx.solved_challenges(None))!=1:
            raise RuntimeError('Recovery duplicated or lost platform evidence')
        integrity=gw.cx.conn.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity!='ok':raise RuntimeError('SQLite integrity check failed')
        return {'job_state':'done','platform_facts':facts,'queue_length':0,'sqlite_integrity':integrity}
    finally:gw.cx.close()


def run_scenario(scenario):
    if scenario not in SCENARIOS:raise ValueError('Unknown crash scenario')
    with tempfile.TemporaryDirectory(prefix='binshao-crash-') as temporary:
        workspace=Path(temporary)
        (workspace/'state.json').write_text('{"generation":"old"}',encoding='utf-8')
        script=str(Path(__file__).resolve())
        env=environment(workspace)
        process=subprocess.Popen([sys.executable,script,'--child',scenario,'--workspace',str(workspace)],
                                 cwd=ROOT,env=env,stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+20
            while not (workspace/'ready').exists():
                if process.poll() is not None:
                    _,stderr=process.communicate()
                    raise RuntimeError('Crash fixture exited before boundary: '+stderr.decode('utf-8','replace')[-2000:])
                if time.monotonic()>=deadline:raise TimeoutError('Crash fixture did not reach boundary')
                time.sleep(.01)
            if scenario=='state_lock':
                sys.path.insert(0,str(ROOT))
                sys.path.insert(0,str(ROOT / "harness" / "src"))
                from oi_core.storage.atomic import StateLock
                try:other=StateLock(workspace/'dispatcher.lock')
                except RuntimeError:pass
                else:
                    other.close()
                    raise RuntimeError('State lock admitted two simultaneous owners')
            process.kill()
            process.communicate(timeout=10)
            results=[]
            # Two fresh processes establish restart idempotency, not in-memory reuse.
            for _ in range(2):
                completed=subprocess.run([sys.executable,script,'--check',scenario,'--workspace',str(workspace)],
                    cwd=ROOT,env=env,stdin=subprocess.DEVNULL,capture_output=True,text=True,encoding='utf-8',timeout=20)
                if completed.returncode:
                    raise RuntimeError('Recovery check failed: '+completed.stderr[-2000:])
                results.append(json.loads(completed.stdout))
            if results[0]!=results[1]:raise RuntimeError('Recovery is not idempotent across restarts')
            return {'scenario':scenario,'status':'passed','restarts':2,'evidence':results[0]}
        finally:
            if process.poll() is None:process.kill()
            process.communicate(timeout=10)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--child',choices=SCENARIOS)
    mode.add_argument('--check',choices=SCENARIOS)
    parser.add_argument('--workspace',type=Path)
    parser.add_argument('--report',type=Path,default=ROOT/'verification'/'crash-recovery.json')
    args=parser.parse_args()
    if args.child or args.check:
        if args.workspace is None:parser.error('--workspace is required for internal modes')
        if args.child:child(args.child,args.workspace)
        else:print(json.dumps(check(args.check,args.workspace)))
        return 0
    report={'started_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),'checks':[],
            'production_accepted':False,'physical_power_loss_tested':False,'docker_tested':False}
    for scenario in SCENARIOS:
        try:entry=run_scenario(scenario)
        except Exception as exc:entry={'scenario':scenario,'status':'failed','detail':str(exc)[:2000]}
        report['checks'].append(entry)
        print(scenario+': '+entry['status'],flush=True)
    report['passed']=all(entry['status']=='passed' for entry in report['checks'])
    report['finished_utc']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
    args.report.parent.mkdir(parents=True,exist_ok=True)
    args.report.write_text(json.dumps(report,indent=2),'utf-8')
    return 0 if report['passed'] else 1


if __name__=='__main__':sys.exit(main())
