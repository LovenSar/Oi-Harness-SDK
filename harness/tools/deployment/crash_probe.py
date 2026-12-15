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

ROOT=Path(__file__).resolve().parents[3]
SCENARIOS=('atomic_before_replace','atomic_after_replace','state_lock')


def environment(workspace):
    env={key:value for key,value in os.environ.items()
         if not key.startswith(('CORTEX_','CTFY_','LLM_','OPENAI_','RESEARCH_'))}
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
    elif scenario=='state_lock':
        lock=StateLock(workspace/'dispatcher.lock')
        try:pause()
        finally:lock.close()


def check(scenario,workspace):
    sys.path.insert(0,str(ROOT))
    sys.path.insert(0,str(ROOT / "harness" / "src"))
    from oi_core.storage.atomic import StateLock,read_artifact
    if scenario.startswith('atomic_'):
        expected='old' if scenario=='atomic_before_replace' else 'new'
        if read_artifact(workspace/'state.json')['generation']!=expected:
            raise RuntimeError('Atomic state did not retain the expected complete generation')
        return {'generation':expected}
    if scenario=='state_lock':
        StateLock(workspace/'dispatcher.lock').close()
        return {'new_owner_acquired':True}
    raise ValueError('Unknown crash scenario')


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
