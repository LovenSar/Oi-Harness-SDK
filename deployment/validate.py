#!/usr/bin/env python3
"""Offline regression gate. Records unavailable checks without claiming they passed."""
import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    logs = ROOT / 'verification';logs.mkdir(exist_ok=True)
    report = {'started_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'checks': []}
    pythonpath = os.pathsep.join([str(ROOT / 'harness' / 'src'), str(ROOT), *(p for p in [os.environ.get('PYTHONPATH')] if p)])
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1', 'PYTHONPATH': pythonpath}
    def command(name, args, cwd=ROOT):
        start=time.monotonic()
        with (logs / (name + '.txt')).open('w', encoding='utf-8') as log:
            try:
                code=subprocess.run(args, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                                    timeout=1200).returncode
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.write(type(exc).__name__ + ': ' + str(exc) + '\n')
                code=1
        report['checks'].append({'name': name, 'status': 'passed' if code == 0 else 'failed',
                                 'seconds': round(time.monotonic()-start, 2), 'log': name+'.txt'})
        print(name + ': ' + ('passed' if code == 0 else 'FAILED'), flush=True)
    for name, directory, suite in [('core-tests', ROOT, 'harness/verification/tests'), ('brain-tests', ROOT/'harness'/'legacy_apps'/'brain', 'tests')]:
        command(name, [sys.executable, '-m', 'unittest', 'discover', '-s', suite, '-v'], directory)
    try:
        files=[p for p in ROOT.rglob('*.py') if not any(x in p.parts for x in ('vendor','__pycache__','verification','legacy','archive'))]
        for path in files: ast.parse(path.read_text('utf-8-sig'), filename=str(path))
        report['checks'].append({'name':'python-syntax', 'status':'passed', 'files':len(files)})
    except (OSError, ValueError, SyntaxError) as exc:
        report['checks'].append({'name':'python-syntax','status':'failed','detail':str(exc)})
    node=os.getenv('NODE') or shutil.which('node')
    if node:
        command('frontend-tests',[node,'--test','harness/verification/tests/frontend.test.cjs','harness/verification/tests/lab_frontend.test.cjs'])
        for path in (ROOT/'harness'/'legacy_apps'/'brain'/'aovs'/'static').glob('*.js'):
            command('syntax-'+path.stem,[node,'--check',str(path)])
    else: report['checks'].append({'name':'frontend-tests','status':'unavailable','detail':'Node.js required'})
    shell = os.getenv('BASH') or shutil.which('bash') or shutil.which('sh')
    shell_excluded = {'vendor', 'verification', 'backups', '_temp', '.venv', '.git'}
    shell_files = sorted(
        p for p in ROOT.rglob('*.sh')
        if not any(part in shell_excluded for part in p.relative_to(ROOT).parts)
    )
    if not shell:
        report['checks'].append({'name': 'shell-syntax', 'status': 'unavailable', 'detail': 'Bash required'})
    elif not shell_files:
        report['checks'].append({'name': 'shell-syntax', 'status': 'passed', 'files': 0})
        print('shell-syntax: passed (0 files)', flush=True)
    else:
        start = time.monotonic()
        failed = False
        with (logs / 'shell-syntax.txt').open('w', encoding='utf-8') as log:
            for path in shell_files:
                rel = path.relative_to(ROOT).as_posix()
                log.write(f'$ {shell} -n {rel}\n')
                log.flush()
                try:
                    code = subprocess.run(
                        [shell, '-n', str(path)],
                        cwd=ROOT,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=1200,
                    ).returncode
                except (OSError, subprocess.TimeoutExpired) as exc:
                    log.write(type(exc).__name__ + ': ' + str(exc) + '\n')
                    code = 1
                if code != 0:
                    failed = True
        report['checks'].append({
            'name': 'shell-syntax',
            'status': 'failed' if failed else 'passed',
            'files': len(shell_files),
            'seconds': round(time.monotonic() - start, 2),
            'log': 'shell-syntax.txt',
        })
        print('shell-syntax: ' + ('FAILED' if failed else 'passed'), flush=True)
    if shutil.which('docker'):
        command('compose-config',['docker','compose','--profile','build','config','--quiet'])
    else: report['checks'].append({'name':'docker-acceptance','status':'unavailable','detail':'Docker not installed; build and integration must run on Linux'})
    # Missing Node/Bash or a skipped required check is not a successful gate.
    # Docker is explicitly separate: source validation can run on a non-Docker host.
    required={'core-tests','brain-tests','python-syntax','frontend-tests','shell-syntax',
              'syntax-app','syntax-autonomy','syntax-lab'}
    statuses={check['name']:check['status'] for check in report['checks']}
    report['required_checks']=sorted(required)
    report['offline_passed']=(all(statuses.get(name)=='passed' for name in required)
                              and all(c['status']!='failed' for c in report['checks']))
    report['production_accepted']=False
    report['note']='Unit tests do not replace image builds, Docker smoke, live provider checks, backup recovery and soak testing.'
    (logs/'validation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
    return 0 if report['offline_passed'] else 1


if __name__=='__main__':sys.exit(main())
