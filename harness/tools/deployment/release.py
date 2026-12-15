#!/usr/bin/env python3
"""Local release operations; secrets are prompted, never passed on command lines."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SECRET_NAMES = ('research_api_key', 'solver_api_key', 'platform_token', 'gateway_token')
VOLUMES = ('binshao_brain_data', 'binshao_gateway_data', 'binshao_runs')
IMAGE_SERVICES = ('workbench', 'gateway', 'champion-image')
SANDBOX_IMAGE = 'python:3.12-slim'
LOCK_VERSION = 1
MUTATING_COMMANDS = {'init', 'set-secret', 'backup', 'restore', 'build', 'pull', 'push', 'up', 'stop'}
HELPER_LABEL = 'binshao.release.operation'


@contextmanager
def operation_lock():
    """Serialize this delivery directory's operations; never unlink the lock inode."""
    path = ROOT / '.release-operation.lock'
    if path.is_symlink(): raise ValueError('Release operation lock must not be a link')
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_NONBLOCK', 0), 0o600)
    with os.fdopen(descriptor, 'a+b') as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode): raise ValueError('Invalid release operation lock')
        if os.name == 'nt':
            import msvcrt
            if metadata.st_size == 0:
                stream.write(b'0');stream.flush()
            stream.seek(0)
            try: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc: raise ValueError('Another release operation is active in this delivery directory') from exc
        else:
            import fcntl
            try: fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc: raise ValueError('Another release operation is active in this delivery directory') from exc
        try:
            yield
        finally:
            if os.name == 'nt':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def run(args, *, capture=False, **kwargs):
    return subprocess.run(args, cwd=ROOT, check=True, text=True, encoding='utf-8',
        stdout=subprocess.PIPE if capture else None, **kwargs).stdout


def compose(*args, override=None, **kwargs):
    extra = ['-f', str(override)] if override is not None else []
    return run(['docker', 'compose', '--project-name', 'binshao', '--project-directory', str(ROOT),
                '-f', str(ROOT / 'compose.yaml'), *extra, '--profile', 'build', *args], **kwargs)


def settings():
    values = {}
    path = ROOT / '.env'
    if path.exists():
        for line in path.read_text('utf-8').splitlines():
            if line.strip() and not line.lstrip().startswith('#') and '=' in line:
                key, value = line.split('=', 1);values[key.strip()] = value.strip()
    return {**values, **os.environ}


def initialize():
    directory = ROOT / 'secrets';directory.mkdir(mode=0o700, exist_ok=True)
    if os.name != 'nt': directory.chmod(0o700)
    for name in SECRET_NAMES:
        path = directory / (name + '.txt')
        if path.exists(): continue
        value = secrets.token_urlsafe(40) if name == 'gateway_token' else ''
        path.write_text(value, encoding='utf-8')
        # Compose file secrets retain host modes; the nonroot workbench must read them.
        # The parent directory remains private on the host.
        if os.name != 'nt': path.chmod(0o444)
    if not (ROOT / '.env').exists(): shutil.copy2(ROOT / '.env.example', ROOT / '.env')
    print('Initialized .env and secrets/. Configure keys with set-secret; existing values were preserved.')


def write_secret(path, value):
    """Commit a complete secret atomically, preserving the previous value on failure."""
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Secret paths must not be symlinks')
    fd, temporary = tempfile.mkstemp(prefix='.secret-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != 'nt': os.chmod(temporary, 0o444)
        # Windows cannot replace a read-only destination. Its host ACL remains the boundary.
        os.replace(temporary, path)
        if os.name != 'nt':
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def set_secret(name):
    path = ROOT / 'secrets' / (name + '.txt')
    if not path.parent.is_dir(): raise ValueError('Run init first')
    value = getpass.getpass(name + ': ').strip()
    if not value or any(c in value for c in '\r\n\x00"\\'):
        raise ValueError('Secret must be one nonempty line without quotes or backslashes')
    if name == 'gateway_token' and len(value) < 32: raise ValueError('Gateway token requires at least 32 characters')
    write_secret(path, value)
    print('Secret saved. Recreate services after changing credentials.')


def doctor(require_keys=True):
    if not shutil.which('docker'): raise ValueError('Docker CLI is not installed')
    info = json.loads(run(['docker', 'info', '--format', '{{json .}}'], capture=True))
    if info.get('OSType') != 'linux': raise ValueError('Linux containers are required')
    version = run(['docker', 'version', '--format', '{{.Server.Version}}'], capture=True).strip()
    if int(version.split('.')[0]) < 26: raise ValueError('Docker Engine 26+ is required for volume-subpath')
    arch = info.get('Architecture', '')
    if arch not in {'x86_64', 'amd64'}: raise ValueError('The bundled champion tools target linux/amd64')
    if any('rootless' in option for option in info.get('SecurityOptions', [])):
        raise ValueError('This deployment targets a dedicated rootful Linux Docker host')
    compose_version = run(['docker', 'compose', 'version', '--short'], capture=True).strip().lstrip('v')
    if tuple(int(x) for x in compose_version.split('.')[:2]) < (2, 24): raise ValueError('Docker Compose 2.24+ required')
    config = json.loads(compose('config', '--format', 'json', capture=True))
    if require_keys:
        for name in SECRET_NAMES:
            source = config.get('secrets', {}).get(name, {}).get('file')
            if not isinstance(source, str) or not source:
                raise ValueError('Configure file secret: ' + name)
            path = Path(source)
            if not path.is_absolute(): path = ROOT / path
            if not path.is_file(): raise ValueError('Configure secret: ' + name)
            value = path.read_text('utf-8').strip()
            if not value: raise ValueError('Configure secret: ' + name)
            if name == 'gateway_token' and len(value) < 32:
                raise ValueError('Gateway token requires at least 32 characters')
        competition = config['services']['gateway'].get('environment', {}).get('CORTEX_COMPETITION')
        if not isinstance(competition, str) or not competition.strip():
            raise ValueError('Set CORTEX_COMPETITION in .env or the environment')
    print('Docker prerequisites passed:', version, arch)
    return config


def image_references(config):
    references = {name: config['services'][name]['image'] for name in IMAGE_SERVICES}
    references['sandbox'] = SANDBOX_IMAGE
    if any(not isinstance(ref, str) or not ref for ref in references.values()):
        raise ValueError('Every release image must have a configured reference')
    return references


def inspect_images(config):
    images = {}
    for name, ref in image_references(config).items():
        result = json.loads(run(['docker', 'image', 'inspect', ref], capture=True))
        if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
            raise ValueError('Invalid image metadata: ' + name)
        metadata = result[0]
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', str(metadata.get('Id', ''))):
            raise ValueError('Invalid image ID: ' + name)
        if metadata.get('Os') != 'linux' or metadata.get('Architecture') != 'amd64':
            raise ValueError('Release images must target linux/amd64: ' + name)
        digests = metadata.get('RepoDigests') or []
        if not isinstance(digests, list) or any(not isinstance(value, str) for value in digests):
            raise ValueError('Invalid image digests: ' + name)
        images[name] = {'reference': ref, 'id': metadata['Id'], 'digests': digests,
                        'os': metadata['Os'], 'architecture': metadata['Architecture']}
    return images


def record_images(images, operation):
    """A successful build/pull records identity, never production acceptance."""
    path = ROOT / 'release-lock.json'
    if path.is_symlink(): raise ValueError('Release lock must not be a symlink')
    payload = {'schema_version': LOCK_VERSION, 'created_utc': datetime.now(UTC).isoformat(),
               'operation': operation, 'production_accepted': False, 'images': images}
    fd, temporary = tempfile.mkstemp(prefix='.release-lock-', dir=ROOT)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != 'nt':
            fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)
    print('Recorded image identities in release-lock.json')
    print('Image identities do not certify Docker smoke, live-provider or production acceptance.')


def verify_images(config, expected_images):
    images = inspect_images(config)
    for name, actual in images.items():
        expected = expected_images[name]
        if (not isinstance(expected, dict)
                or any(expected.get(key) != actual[key] for key in ('reference', 'id', 'os', 'architecture'))):
            raise ValueError('Release image identity changed: ' + name + '; run build or pull for the intended release')
    return images


def locked_images(config):
    path = ROOT / 'release-lock.json'
    try:
        lock = json.loads(path.read_text('utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('Missing or unreadable release-lock.json; run release.py build or pull first') from exc
    expected_roles = set(IMAGE_SERVICES) | {'sandbox'}
    if (not isinstance(lock, dict) or lock.get('schema_version') != LOCK_VERSION
            or not isinstance(lock.get('images'), dict) or set(lock['images']) != expected_roles):
        raise ValueError('Unsupported release lock; run release.py build or pull again')
    return verify_images(config, lock['images'])


@contextmanager
def pinned_runtime(images, *, publishing=False):
    """Resolve running services and future job containers by immutable local IDs."""
    key = 'reference' if publishing else 'id'
    services = {name: {'image': images[name][key], 'pull_policy': 'never'} for name in IMAGE_SERVICES}
    if not publishing:
        services['gateway']['environment'] = {
            'CHAMPION_IMAGE': images['champion-image']['id'],
            'AOVS_SANDBOX_IMAGE': images['sandbox']['id'],
        }
    with tempfile.TemporaryDirectory(prefix='binshao-runtime-') as temporary:
        path = Path(temporary) / 'compose.json'
        path.write_text(json.dumps({'services': services}), 'utf-8')
        yield path


def assert_volumes_idle(volumes):
    """Sibling solver containers outlive Compose services after an abrupt stop."""
    for name in volumes:
        users = run(['docker', 'ps', '-q', '--filter', 'volume=' + name], capture=True).split()
        if users:
            raise ValueError('Volume still used by running containers: ' + name + '; stop/reconcile owned jobs before retrying')


def assert_no_active_helpers():
    # A killed CLI releases its OS lock while daemon-owned containers survive.
    if run(['docker', 'ps', '-q', '--filter', 'label=' + HELPER_LABEL], capture=True, timeout=20).split():
        raise ValueError('Active archive helper found; services remain stopped until its operation is reconciled')


def cleanup_archive_helper(name, token):
    """A successful daemon query proves absence; a failed inspect never does."""
    command = ['docker', 'ps', '-aq', '--no-trunc', '--filter', 'name=^/' + name + '$']
    identifiers = run(command, capture=True, timeout=20).split()
    if not identifiers: return
    if len(identifiers) != 1 or not re.fullmatch(r'[a-f0-9]{64}', identifiers[0]):
        raise ValueError('Unexpected archive helper identity; services remain stopped')
    identifier = identifiers[0]
    metadata = json.loads(run(['docker', 'container', 'inspect', identifier], capture=True, timeout=20))
    if (not isinstance(metadata, list) or len(metadata) != 1 or not isinstance(metadata[0], dict)
            or metadata[0].get('Name') != '/' + name
            or metadata[0].get('Config', {}).get('Labels', {}).get(HELPER_LABEL) != token):
        raise ValueError('Archive helper ownership mismatch; refusing removal, services remain stopped')
    run(['docker', 'rm', '-f', identifier], capture=True, timeout=20)
    if run(command, capture=True, timeout=20).split():
        raise ValueError('Archive helper still exists; services remain stopped')


def archive(mode, directory):
    with operation_lock():
        return _archive(mode, directory)


def _archive(mode, directory):
    if mode not in {'backup', 'restore'}: raise ValueError('Invalid archive operation')
    directory = Path(directory).expanduser().resolve()
    if mode == 'backup' and directory.exists(): raise ValueError('Backup destination must not already exist')
    if mode == 'restore' and not directory.is_dir(): raise ValueError('Backup directory is missing')
    config = doctor(require_keys=False)
    volumes = tuple(config['volumes'][key]['name'] for key in ('brain_data', 'gateway_data', 'runs'))
    if volumes != VOLUMES:
        raise ValueError('Backup expects the canonical binshao volume names; configuration differs')
    image = locked_images(config)['workbench']['id']
    assert_no_active_helpers()
    running = compose('ps', '--services', '--status', 'running', capture=True).split()
    restart_services = [name for name in ('gateway', 'workbench') if name in running]
    if mode == 'restore' and restart_services:
        raise ValueError('Stop services before restore; restore only into empty volumes')
    for name in volumes:
        if mode == 'backup': run(['docker', 'volume', 'inspect', name], capture=True)
        else: run(['docker', 'volume', 'create', name], capture=True)
    if mode == 'backup': directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    token = secrets.token_hex(16)
    helper_name = 'binshao-archive-' + token
    args = ['docker', 'create', '--name', helper_name, '--label', HELPER_LABEL + '=' + token,
            '--pull=never', '--network=none', '--read-only',
            '--tmpfs', '/tmp:rw,nosuid,noexec,size=16m', '--user=0:0', '--entrypoint=python', '--cap-drop=ALL',
            '--cap-add=CHOWN', '--cap-add=DAC_OVERRIDE', '--security-opt=no-new-privileges', '-i']
    for name in volumes:
        args += ['--mount', f'type=volume,source={name},target=/volumes/{name}' + (',readonly' if mode == 'backup' else '')]
    args += ['--mount', f'type=bind,source={directory},target=/backup' + (',readonly' if mode == 'restore' else ''), image, '-', mode]
    helper_attempted = False
    try:
        if mode == 'backup': compose('stop', 'workbench', 'gateway')
        assert_volumes_idle(volumes)
        helper_attempted = True
        identifier = run(args, capture=True, timeout=60).strip()
        if not re.fullmatch(r'[a-f0-9]{64}', identifier): raise ValueError('Invalid archive helper container ID')
        run(['docker', 'start', '-a', '-i', identifier],
            input=(ROOT / 'harness' / 'tools' / 'deployment' / 'volume_archive.py').read_text('utf-8'))
        state = json.loads(run(['docker', 'container', 'inspect', '--format', '{{json .State}}', identifier],
                               capture=True, timeout=20))
        if (not isinstance(state, dict) or state.get('Running') is not False
                or type(state.get('ExitCode')) is not int or state['ExitCode'] != 0):
            raise ValueError('Archive helper did not finish successfully')
    finally:
        archive_error = sys.exc_info()[1]
        cleanup_error = None
        if helper_attempted:
            try: cleanup_archive_helper(helper_name, token)
            except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
                cleanup_error = exc
                detail = 'Archive helper cleanup could not be confirmed; services remain stopped: ' + str(exc)
                exc.add_note(detail)
                if archive_error is not None:
                    archive_error.add_note(detail)
        if cleanup_error is not None and archive_error is None: raise cleanup_error
        if mode == 'backup' and restart_services and cleanup_error is None:
            # Resume the existing containers with their pinned image IDs and mounts.
            # Re-resolving `up` here could recreate them from changed image tags.
            try:
                assert_no_active_helpers()
                compose('start', '--wait', '--wait-timeout', '180', *restart_services)
            except (OSError, ValueError, subprocess.SubprocessError) as restart_error:
                if archive_error is None: raise
                archive_error.add_note('Service restart also failed: ' + str(restart_error))
    print(mode.capitalize() + ' completed: ' + str(directory))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('init', 'doctor', 'validate', 'build', 'push', 'pull', 'up', 'stop', 'status', 'access'):
        sub.add_parser(command)
    p = sub.add_parser('set-secret');p.add_argument('name', choices=SECRET_NAMES)
    for command in ('backup', 'restore'):
        p = sub.add_parser(command);p.add_argument('directory')
    args = parser.parse_args()
    if args.command in MUTATING_COMMANDS:
        with operation_lock(): return dispatch(args)
    return dispatch(args)


def dispatch(args):
    if args.command == 'init': return initialize()
    if args.command == 'set-secret': return set_secret(args.name)
    if args.command == 'validate': return run([sys.executable, str(ROOT / 'harness' / 'tools' / 'deployment' / 'validate.py')])
    if args.command in {'backup', 'restore'}: return _archive(args.command, args.directory)
    config = doctor(require_keys=args.command in {'up','doctor'})
    if args.command == 'doctor': return
    if args.command == 'build':
        run([sys.executable, str(ROOT / 'harness' / 'tools' / 'deployment' / 'validate.py')])
        compose('build', '--pull')
        run(['docker', 'pull', SANDBOX_IMAGE])
        record_images(inspect_images(config), 'build')
    elif args.command == 'push':
        if any(ref.startswith('local/') for name, ref in image_references(config).items() if name in IMAGE_SERVICES):
            raise ValueError('Set REGISTRY before building and pushing')
        images = locked_images(config)
        with pinned_runtime(images, publishing=True) as override:
            compose('push', *IMAGE_SERVICES, override=override)
        # Digest metadata can change after push; identity must still match the pre-push lock.
        record_images(verify_images(config, images), 'push')
    elif args.command == 'pull':
        compose('pull', *IMAGE_SERVICES)
        run(['docker', 'pull', SANDBOX_IMAGE])
        record_images(inspect_images(config), 'pull')
    elif args.command == 'up':
        assert_no_active_helpers()
        with pinned_runtime(locked_images(config)) as override:
            compose('up', '-d', '--no-build', '--pull', 'never', '--force-recreate',
                    '--wait', '--wait-timeout', '180', 'gateway', 'workbench', override=override)
    elif args.command == 'stop': compose('stop', 'workbench', 'gateway')
    elif args.command == 'status': compose('ps')
    elif args.command == 'access': compose('exec', '-T', 'workbench', 'python', 'deployment/access.py')


def cli():
    try: main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        for note in getattr(exc, '__notes__', ()):
            print('DETAIL: ' + note, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__': sys.exit(cli())
