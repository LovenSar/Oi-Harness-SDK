#!/usr/bin/env python3
"""Exercise built images with isolated Docker resources and local fixtures only."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
SECRET_NAMES = ('research_api_key', 'solver_api_key', 'platform_token', 'gateway_token')
VOLUME_KEYS = ('brain_data', 'gateway_data', 'runs')
IMAGE_SERVICES = ('workbench', 'gateway', 'champion-image')
SANDBOX_IMAGE = 'python:3.12-slim'
ACCEPTANCE_CHECKS = ('preflight', 'image_identity', 'isolated_docker_acceptance', 'bundled_templates',
                     'initial_services_healthy', 'sandbox_isolation', 'solver_receipt_graph',
                     'restart_persistence', 'backup_restore_no_replay_and_cleanup', 'source_resource_cleanup')


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class AcceptanceReport:
    """Write only acceptance metadata, never Compose configuration or credentials."""
    def __init__(self, path, project):
        self.path = path
        self.data = {'schema': 1, 'status': 'running', 'project': project,
                     'started_utc': utc_now(), 'finished_utc': None, 'images': {},
                     'checks': {name: {'status': 'not_run', 'started_utc': None, 'finished_utc': None}
                                for name in ACCEPTANCE_CHECKS},
                     'production_accepted': False,
                     'scope': 'Isolated Docker fixtures; excludes real model/platform integration and long-term soak'}
        self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.acceptance-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(self.data, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary): os.unlink(temporary)

    def finish(self, error=None):
        checks = self.data['checks']
        passed = error is None and checks and all(check['status'] == 'passed' for check in checks.values())
        self.data.update(status='passed' if passed else 'failed', finished_utc=utc_now())
        if error is not None: self.data['error_type'] = type(error).__name__
        self.save()


@contextmanager
def acceptance_check(report, name):
    if report is None:
        yield
        return
    item = {'status': 'running', 'started_utc': utc_now(), 'finished_utc': None}
    report.data['checks'][name] = item
    report.save()
    try:
        yield
    except BaseException as exc:
        item.update(status='failed', error_type=type(exc).__name__, finished_utc=utc_now())
        report.save()
        raise
    else:
        item.update(status='passed', finished_utc=utc_now())
        report.save()


def pin_images(base, report=None):
    """Resolve tags once, then run every fixture and restored service by immutable ID."""
    config = copy.deepcopy(base)
    references = {name: config['services'][name]['image'] for name in IMAGE_SERVICES}
    references['sandbox'] = SANDBOX_IMAGE
    references['fixture'] = config['services']['fixture']['image']
    cache, images = {}, {}
    for role, reference in references.items():
        require(isinstance(reference, str) and reference and not reference.startswith('-'), 'Invalid image reference')
        if reference not in cache:
            result = json.loads(run(['docker', 'image', 'inspect', reference], capture=True))
            require(isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict),
                    'Invalid Docker image inspection')
            image = result[0]
            require(re.fullmatch(r'sha256:[a-f0-9]{64}', image.get('Id', '')), 'Invalid Docker image identity')
            require(image.get('Os') == 'linux' and image.get('Architecture') == 'amd64',
                    'Docker acceptance requires linux/amd64 images')
            cache[reference] = {'reference': reference, 'id': image['Id'], 'os': 'linux', 'architecture': 'amd64'}
        images[role] = dict(cache[reference])
        if report is not None:
            report.data['images'][role] = images[role]
            report.save()
    for name in IMAGE_SERVICES:
        config['services'][name]['image'] = images[name]['id']
    config['services']['fixture']['image'] = images['fixture']['id']
    config['services']['gateway']['environment'].update({
        'CHAMPION_IMAGE': images['champion-image']['id'],
        'AOVS_SANDBOX_IMAGE': images['sandbox']['id'],
    })
    return config, images

# These fixture programs run only after the isolated source services are stopped.
# Use application APIs to create valid records without starting a scheduler.
BRAIN_RESTORE_SEED = '''import json,sys
from pathlib import Path
from aovs.service import Workbench
w=Workbench(Path(sys.argv[1]))
try:
    project=w.store.create_project('Docker restore acceptance',allow_network=False)
    source=w.store.add_source(project['id'],'Durable restore evidence','RESTORE_EVIDENCE_OK')
    mission=w.missions.create(project['id'],{'goal':'Offline restore fixture','policy':{'profiles':['demo']}})
    print(json.dumps({'project_id':project['id'],'source_id':source['id'],'mission_id':mission['id']}))
finally:w.close()
'''

GATEWAY_RESTORE_SEED = '''import json,sys,time
from pathlib import Path
from adapters.ctf.cortex import Cortex
from oi_core.storage.atomic import atomic_json
state,runs=Path(sys.argv[1]),Path(sys.argv[2])
jobs=json.loads((state/'jobs.json').read_text('utf-8'))
completed=jobs[sys.argv[3]]
cx=Cortex(str(state/'cortex.db'))
try:
    challenge='RESTORE-PENDING'
    iid=cx.open_intent(challenge,0,20,cx.knowledge_version(challenge,completed['meta']))
    jobs['job-restore-pending']={'id':'job-restore-pending','challenge_id':challenge,'state':'queued',
        'tier':0,'intent_id':iid,'meta':completed['meta'],'timeout':300,
        'run_dir':'/runs/RESTORE-PENDING/job-restore-pending',
        'created_at':time.strftime('%Y-%m-%dT%H:%M:%S')}
    atomic_json(state/'jobs.json',jobs)
    (runs/'restore-evidence.txt').write_text('RESTORE_EVIDENCE_OK',encoding='utf-8')
    print(json.dumps({'pending_job_id':'job-restore-pending','pending_intent_id':iid}))
finally:cx.close()
'''

RESTORE_INSPECT = '''import json,sqlite3,sys
from pathlib import Path
root=Path(sys.argv[1]);expected=json.loads(sys.argv[2]);started=sys.argv[3]=='started'
def require(condition,detail):
    if not condition:raise RuntimeError(detail)
brain=root/'binshao_brain_data';state=root/'binshao_gateway_data';runs=root/'binshao_runs'
for directory in (brain,state,runs):
    require(not (directory/'.restore-in-progress').exists(),'Incomplete restore guard remains')
review=brain/'runtime'/'restore-import.json' if started else brain/'RESTORE_REQUIRES_REVIEW.json'
require(review.is_file(),'Restore review evidence missing')
require((runs/'restore-evidence.txt').read_text('utf-8')=='RESTORE_EVIDENCE_OK','Task evidence lost')
jobs=json.loads((state/'jobs.json').read_text('utf-8'))
completed=jobs[expected['completed_job_id']]
require(completed['state']=='done','Completed job lost')
require(completed['result']['verification_source']=='launcher_platform','Trusted result lost')
receipt=json.loads((runs/'.verified'/(completed['id']+'.json')).read_text('utf-8'))
require(receipt.get('verification_source')=='launcher_platform','Trusted receipt lost')
pending=jobs[expected['pending_job_id']]
require(pending['state']==('failed' if started else 'interrupted'),'Queued work was replayed')
db=sqlite3.connect((brain/'research.sqlite3').as_uri()+'?mode=ro',uri=True)
try:
    source=db.execute('SELECT text FROM sources WHERE id=? AND project_id=?',
        (expected['source_id'],expected['project_id'])).fetchone()
    require(source and source[0]=='RESTORE_EVIDENCE_OK','Research evidence lost')
    mission=db.execute('SELECT state,calls,rounds FROM missions WHERE id=?',(expected['mission_id'],)).fetchone()
    require(mission==('paused' if started else 'scheduled',0,0),'Mission replayed or was not paused')
finally:db.close()
db=sqlite3.connect((state/'cortex.db').as_uri()+'?mode=ro',uri=True)
try:
    intent=db.execute('SELECT state,outcome FROM cortex_intent WHERE id=?',(expected['pending_intent_id'],)).fetchone()
    require(intent and intent[0]==('failed' if started else 'open'),'Pending intent was not reconciled')
    if started:
        require(json.loads(intent[1]).get('stop_reason')=='interrupted','Pending work was executed')
        require(not (runs/'RESTORE-PENDING'/'job-restore-pending').exists(),'Pending task directory was created')
    facts=db.execute("SELECT COUNT(*) FROM cortex_fact WHERE challenge_id=? AND type='flag_submitted' AND provenance='platform'",
        (completed['challenge_id'],)).fetchone()[0]
    require(facts>0,'Platform-confirmed graph evidence lost')
finally:db.close()
print('RESTORE_INSPECTION_OK')
'''


def run(args, *, input=None, capture=False, timeout=300):
    return subprocess.run(args, cwd=ROOT, check=True, input=input, text=True, encoding='utf-8',
        timeout=timeout,
        stdout=subprocess.PIPE if capture else None).stdout


def require(condition, detail):
    if not condition: raise RuntimeError(str(detail))


def isolated_config(base, project, directory):
    """Materialize a full config so Compose merge rules cannot retain production mounts."""
    require(re.fullmatch(r'binshao-smoke-[a-f0-9]{12}', project), 'Invalid smoke project identity')
    config = copy.deepcopy(base)
    config['name'] = project
    config['services'] = {name: config['services'][name] for name in ('gateway', 'workbench', 'fixture')}
    for service in config['services'].values():
        service.pop('build', None)
        service.pop('profiles', None)
        service.pop('container_name', None)
        service.pop('ports', None)
        service['restart'] = 'no'
        service['pull_policy'] = 'never'
    config['volumes'] = {name: {'name': project + '_' + name}
                         for name in ('brain_data', 'gateway_data', 'runs')}
    config['networks'] = {
        'default': {'name': project + '_control', 'internal': True},
        'agents': {'name': project + '_agents', 'internal': True},
    }
    config['secrets'] = {name: {'file': str(directory / (name + '.txt'))} for name in SECRET_NAMES}
    gateway = config['services']['gateway']
    gateway['environment'].update({
        'CORTEX_STACK_ID': project,
        'CORTEX_RUNS_VOLUME': project + '_runs',
        'CORTEX_DOCKER_NETWORK': project + '_agents',
        'CORTEX_PLATFORM_URL': 'http://fixture:8080',
        'CORTEX_COMPETITION': 'smoke',
        'LLM_BASE_URL': 'http://fixture:8080/v1',
        'LLM_MODEL': 'fixture',
    })
    workbench = config['services']['workbench']
    workbench['environment'].update({
        'AOVS_CTFY_BASE_URL': 'http://fixture:8080',
        'AOVS_CTFY_COMPETITION': 'smoke',
    })
    # Explicit mount lists are independent of any production Compose changes.
    gateway['volumes'] = [
        {'type': 'volume', 'source': 'gateway_data', 'target': '/state'},
        {'type': 'volume', 'source': 'runs', 'target': '/runs'},
        {'type': 'bind', 'source': '/var/run/docker.sock', 'target': '/var/run/docker.sock'},
    ]
    workbench['volumes'] = [
        {'type': 'volume', 'source': 'brain_data', 'target': '/data'},
        {'type': 'bind', 'source': str(ROOT / 'harness/legacy_apps/brain/deployment/profiles.json'),
         'target': '/run/config/profiles.json', 'read_only': True},
    ]
    gateway['networks'] = {'default': None, 'agents': None}
    workbench['networks'] = {'default': None}
    config['services']['fixture']['networks'] = {'default': None}
    return config


class SmokeStack:
    def __init__(self, project, config_path):
        require(re.fullmatch(r'binshao-smoke-[a-f0-9]{12}', project), 'Invalid smoke project identity')
        self.project = project
        self.config_path = config_path

    def compose(self, *args, input=None, capture=False):
        return run(['docker', 'compose', '--project-name', self.project, '--project-directory', str(ROOT),
                    '-f', str(self.config_path), *args], input=input, capture=capture)

    def gateway(self, path, body=None):
        code = '''import os,json,urllib.request
from pathlib import Path
payload=json.loads(input())
token=Path(os.environ['CORTEX_GATEWAY_TOKEN_FILE']).read_text().strip()
body=payload['body']
request=urllib.request.Request('http://127.0.0.1:8780'+payload['path'],
    data=json.dumps(body).encode() if body is not None else None,
    headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
with urllib.request.urlopen(request,timeout=240) as response:print(response.read().decode())
'''
        return json.loads(self.compose('exec', '-T', 'gateway', 'python', '-c', code,
            input=json.dumps({'path': path, 'body': body}), capture=True))

    def volume_names(self):
        config = json.loads(self.config_path.read_text('utf-8'))
        names = {key: self.project + '_' + key for key in VOLUME_KEYS}
        require(config.get('name') == self.project, 'Smoke config project does not match cleanup identity')
        require(config.get('volumes') == {key: {'name': name} for key, name in names.items()},
                'Refusing volume operation outside isolated smoke volumes')
        return names

    def assert_volumes_idle(self):
        for name in self.volume_names().values():
            require(not run(['docker', 'ps', '-q', '--filter', 'volume=' + name], capture=True).strip(),
                    'Smoke volume still has a running writer: ' + name)

    def volume_helper(self, code, arguments=(), *, backup=None, mode=None, writable=False):
        names = self.volume_names()
        config = json.loads(self.config_path.read_text('utf-8'))
        args = ['docker', 'run', '--rm', '--pull=never', '--network=none', '--read-only',
                '--label', 'aovs.stack=' + self.project, '--log-driver=none',
                '--tmpfs', '/tmp:rw,nosuid,noexec,size=16m', '--user=0:0', '--entrypoint=python',
                '--cap-drop=ALL', '--cap-add=CHOWN', '--cap-add=DAC_OVERRIDE',
                '--security-opt=no-new-privileges', '--memory=1g', '--cpus=1', '--pids-limit=64', '-i']
        for key, name in names.items():
            args += ['--mount', 'type=volume,source=' + name + ',target=/volumes/binshao_' + key
                     + ('' if writable else ',readonly')]
        if backup is not None:
            require(mode in {'backup', 'restore'}, 'Invalid archive helper mode')
            args += ['--mount', 'type=bind,source=' + str(backup) + ',target=/backup'
                     + (',readonly' if mode == 'restore' else '')]
        args += [config['services']['workbench']['image'], '-', *arguments]
        return run(args, input=code, capture=True, timeout=300)

    def finish(self):
        errors = []
        log = ROOT / 'verification' / 'docker-smoke.log'
        try:
            log.parent.mkdir(exist_ok=True)
            output = self.compose('logs', '--no-color', capture=True)
            with log.open('a', encoding='utf-8') as stream:
                stream.write('\n=== ' + self.project + ' ===\n' + output)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append('log collection: ' + str(exc))
        # Stop request producers before removing any outstanding solver/sandbox containers.
        try: self.compose('stop', 'workbench', 'gateway', 'fixture')
        except (OSError, subprocess.SubprocessError) as exc: errors.append('stop: ' + str(exc))
        # Even a partial stop failure must not leave request producers running
        # while the sibling-container sweep runs.
        try: self.compose('rm', '-f', '-s', 'workbench', 'gateway', 'fixture')
        except (OSError, subprocess.SubprocessError) as exc: errors.append('service removal: ' + str(exc))
        try:
            containers = run(['docker', 'ps', '-aq', '--filter', 'label=aovs.stack=' + self.project], capture=True).split()
            require(all(re.fullmatch(r'[a-f0-9]{12,64}', item) for item in containers), 'Invalid Docker container ID')
            if containers: run(['docker', 'rm', '-f', *containers])
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            errors.append('worker cleanup: ' + str(exc))
        try: self.compose('down', '--volumes', '--remove-orphans')
        except (OSError, subprocess.SubprocessError) as exc: errors.append('resource cleanup: ' + str(exc))
        if errors: raise RuntimeError('; '.join(errors))


def restore_roundtrip(stack, completed_job_id):
    """Back up real stopped volumes and boot a separate restored copy with no replay."""
    stack.compose('stop', 'workbench', 'gateway')
    stack.assert_volumes_idle()
    expected = {'completed_job_id': completed_job_id}
    for service, code, arguments in (
            ('workbench', BRAIN_RESTORE_SEED, ('/data',)),
            ('gateway', GATEWAY_RESTORE_SEED, ('/state', '/runs', completed_job_id))):
        expected.update(json.loads(stack.compose('run', '--rm', '--no-deps', '-T',
            '--label', 'aovs.stack=' + stack.project, '--entrypoint', 'python', service,
            '-c', code, *arguments, capture=True)))
    stack.assert_volumes_idle()
    source_config = json.loads(stack.config_path.read_text('utf-8'))
    project = 'binshao-smoke-' + secrets.token_hex(6)
    require(project != stack.project, 'Restore project must differ from source')
    with tempfile.TemporaryDirectory(prefix='restore-', dir=stack.config_path.parent) as temporary:
        directory = Path(temporary)
        backup = directory / 'backup'
        backup.mkdir(mode=0o700)
        config = isolated_config(source_config, project, stack.config_path.parent)
        config_path = directory / 'compose.json'
        config_path.write_text(json.dumps(config, indent=2), 'utf-8')
        restored = SmokeStack(project, config_path)
        # A collision must fail before registering this identity for destructive cleanup.
        require(not run(['docker', 'volume', 'ls', '-q', '--filter', 'name=^' + project + '_'],
                        capture=True).strip(), 'Restore project volumes already exist')
        try:
            archive_code = (ROOT / 'harness' / 'tools' / 'deployment' / 'volume_archive.py').read_text('utf-8')
            stack.volume_helper(archive_code, ('backup',), backup=backup, mode='backup')
            for key, name in restored.volume_names().items():
                run(['docker', 'volume', 'create', '--label', 'com.docker.compose.project=' + project,
                     '--label', 'com.docker.compose.volume=' + key, name], capture=True)
            restored.assert_volumes_idle()
            restored.volume_helper(archive_code, ('restore',), backup=backup, mode='restore', writable=True)
            inspect_args = ('/volumes', json.dumps(expected))
            require('RESTORE_INSPECTION_OK' in restored.volume_helper(RESTORE_INSPECT, (*inspect_args, 'stopped')),
                    'Restored data inspection did not complete')
            restored.compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '180',
                             'fixture', 'gateway', 'workbench')
            require(restored.gateway('/health').get('ok'), 'Restored gateway is unhealthy')
            require(restored.gateway('/jobs/' + completed_job_id)['state'] == 'done',
                    'Completed job lost after restore startup')
            require(restored.gateway('/jobs/' + expected['pending_job_id'])['state'] == 'failed',
                    'Restored queued job was replayed')
            # Observe beyond a scheduler tick; the paused mission must spend no calls.
            time.sleep(4)
            restored.compose('stop', 'workbench', 'gateway')
            restored.assert_volumes_idle()
            require('RESTORE_INSPECTION_OK' in restored.volume_helper(RESTORE_INSPECT, (*inspect_args, 'started')),
                    'Post-startup restored data inspection did not complete')
        finally:
            primary_error = sys.exc_info()[1]
            try: restored.finish()
            except Exception as cleanup_error:
                if primary_error is None: raise
                primary_error.add_note('Restored-stack cleanup also failed: ' + str(cleanup_error))


def exercise(stack, champion_image=None, *, restore=True, report=None):
    # Startup belongs inside cleanup coverage, including partial Compose failures.
    try:
        if champion_image:
            with acceptance_check(report, 'bundled_templates'):
                templates = run(['docker', 'run', '--rm', '--pull=never', '--network=none', '--read-only',
                    '--label', 'aovs.stack=' + stack.project, '--cap-drop=ALL',
                    '--security-opt=no-new-privileges', '--memory=1g', '--cpus=1', '--pids-limit=128',
                    '--log-driver=none', '--tmpfs', '/tmp:rw,nosuid,size=128m,mode=1777',
                    '-e', 'HOME=/tmp', '--entrypoint=nuclei', champion_image,
                    '-duc', '-tl', '-t', '/opt/nuclei-templates/http/exposures/configs/git-config.yaml'],
                    capture=True, timeout=120)
                require('git-config.yaml' in templates, 'Bundled nuclei template could not be loaded')
        with acceptance_check(report, 'initial_services_healthy'):
            stack.compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '180',
                          'fixture', 'gateway', 'workbench')
        code = '''import os
from pathlib import Path
def require(condition, detail):
    if not condition: raise RuntimeError(detail)
require(not Path('/run/secrets/gateway_token').exists(), 'gateway secret exposed')
require(not Path('/var/run/docker.sock').exists(), 'Docker socket exposed')
require(not any('TOKEN' in k or 'API_KEY' in k for k in os.environ), 'credential environment exposed')
require({p.name for p in Path('/sys/class/net').iterdir()} == {'lo'}, 'network interface exposed')
print('ISOLATION_OK')
'''
        with acceptance_check(report, 'sandbox_isolation'):
            result = stack.gateway('/execute', {'code': code, 'timeout_seconds': 10})
            require(result.get('exit_code') == 0 and 'ISOLATION_OK' in result.get('output', ''), result)
        # The production solver image, launcher, broker, receipt writer and graph.
        with acceptance_check(report, 'solver_receipt_graph'):
            job = stack.gateway('/solve', {
                'challenge_id': 'SMOKE-' + secrets.token_hex(6), 'timeout': 300,
                'tier': 0, 'request_id': 'smoke-' + secrets.token_hex(16),
            })
            deadline = time.monotonic() + 180
            result = {'state': 'queued'}
            while time.monotonic() < deadline:
                result = stack.gateway('/jobs/' + job['job_id'])
                if result['state'] not in {'queued', 'running'}: break
                time.sleep(2)
            require(result.get('state') == 'done', result)
            require(result.get('result', {}).get('verification_source') == 'launcher_platform', result)
        with acceptance_check(report, 'restart_persistence'):
            stack.compose('restart', 'gateway')
            stack.compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '180', 'gateway', 'workbench')
            require(stack.gateway('/jobs/' + job['job_id'])['state'] == 'done', 'Completed job lost after restart')
        if restore:
            with acceptance_check(report, 'backup_restore_no_replay_and_cleanup'):
                restore_roundtrip(stack, job['job_id'])
    finally:
        primary_error = sys.exc_info()[1]
        try:
            with acceptance_check(report, 'source_resource_cleanup'):
                stack.finish()
        except Exception as cleanup_error:
            if primary_error is None: raise
            primary_error.add_note('Smoke cleanup also failed: ' + str(cleanup_error))
    if report is None:
        print('PASS: real image execution, receipt-to-graph flow, sandbox isolation, restart persistence'
              + (', volume backup/restore and automatic replay prevention' if restore else ''))


def main():
    project = 'binshao-smoke-' + secrets.token_hex(6)
    report = AcceptanceReport(ROOT / 'verification' / 'docker-acceptance.json', project)
    try:
        with acceptance_check(report, 'preflight'):
            if os.getenv('BINSHAO_DISPOSABLE_TEST_HOST') != '1':
                raise SystemExit('Set BINSHAO_DISPOSABLE_TEST_HOST=1 on a dedicated Docker test host')
            (ROOT / 'verification' / 'docker-smoke.log').write_text('', 'utf-8')
            base = json.loads(run(['docker', 'compose', '--project-name', project, '--project-directory', str(ROOT),
                '-f', str(ROOT / 'compose.yaml'), '-f', str(ROOT / 'harness/tools/deployment/compose.smoke.yaml'),
                '--profile', 'build', 'config', '--format', 'json'], capture=True))
        with acceptance_check(report, 'image_identity'):
            base, _ = pin_images(base, report)
        with acceptance_check(report, 'isolated_docker_acceptance'):
            with tempfile.TemporaryDirectory(prefix='binshao-smoke-') as temporary:
                directory = Path(temporary)
                for name in SECRET_NAMES:
                    path = directory / (name + '.txt')
                    path.write_text('fixture-' + secrets.token_urlsafe(40), 'utf-8')
                    if os.name != 'nt': path.chmod(0o444)
                config = isolated_config(base, project, directory)
                config_path = directory / 'compose.json'
                config_path.write_text(json.dumps(config, indent=2), 'utf-8')
                exercise(SmokeStack(project, config_path), config['services']['gateway']['environment']['CHAMPION_IMAGE'],
                         report=report)
    except BaseException as exc:
        report.finish(exc)
        raise
    else:
        report.finish()
        require(report.data['status'] == 'passed', 'Docker acceptance did not complete every required check')
        print('PASS: pinned-image Docker fixture acceptance; see verification/docker-acceptance.json. '
              'Production acceptance remains pending.')


if __name__ == '__main__': main()
