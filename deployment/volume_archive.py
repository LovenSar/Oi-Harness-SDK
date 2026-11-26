"""Invoked inside a disposable helper container by release.py, with services stopped."""
import hashlib
import json
import os
import stat
import sys
import tarfile
import tempfile
from itertools import chain
from pathlib import Path, PurePosixPath

VOLUMES = ('binshao_brain_data', 'binshao_gateway_data', 'binshao_runs')
ROOT = Path('/volumes')
BACKUP = Path('/backup')
INCOMPLETE = '.restore-in-progress'
REVIEW = 'RESTORE_REQUIRES_REVIEW.json'


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def sync_file(path):
    with path.open('r+b') as stream:
        os.fsync(stream.fileno())


def sync_directory(path):
    if os.name == 'nt': return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def atomic_json(path, data, uid=0):
    fd, temporary = tempfile.mkstemp(prefix='.restore-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        if uid is not None: os.chown(temporary, uid, uid)
        os.replace(temporary, path)
        # Persist guards before extracting data, including across a host power loss.
        sync_directory(path.parent)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def atomic_manifest(manifest):
    path = BACKUP / 'manifest.json'
    try:
        atomic_json(path, manifest, uid=None)
    except BaseException:
        # A failed directory sync after replace must not leave a success marker.
        path.unlink(missing_ok=True)
        raise


def restore_filter(member, destination):
    path = PurePosixPath(member.name)
    if path.is_absolute() or '..' in path.parts or '\\' in member.name:
        raise ValueError('Backup contains an unsafe path')
    if not member.isfile() and not member.isdir():
        raise ValueError('Backup contains a special file')
    if path.parts and path.parts[0] == INCOMPLETE:
        raise ValueError('Backup contains an incomplete restore marker')
    # The fresh review guard must survive an older archived copy or a directory.
    if path.parts and path.parts[0] == REVIEW:
        return None
    filtered = tarfile.data_filter(member, destination)
    if filtered.isdir():
        # data_filter omits directory modes; a default 0755 would expose a
        # formerly private 0700 directory. Preserve existing reader access only.
        filtered = filtered.replace(mode=0o700 | ((member.mode or 0) & 0o055))
    return filtered


def add_regular_tree(archive, root):
    """Preserve every regular path, including hardlinks, without following symlinks."""
    archive.add(root, arcname='.', recursive=False)
    for directory, names, files in os.walk(root, followlinks=False, onerror=walk_error):
        names[:] = [name for name in names if stat.S_ISDIR((Path(directory) / name).lstat().st_mode)]
        for name in [*names, *files]:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
                relative = path.relative_to(root).as_posix()
                if '\\' in relative: raise ValueError('Source contains a path unsupported by restore')
                archive.add(path, arcname='./' + relative, recursive=False)


def sync_tree(root):
    """Make restored data durable before the startup barriers are removed."""
    if os.name == 'nt': return
    for directory, _, files in os.walk(root, topdown=False, onerror=walk_error):
        for path in [*(Path(directory) / name for name in files), Path(directory)]:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try: os.fsync(fd)
            finally: os.close(fd)


def walk_error(error):
    # os.walk defaults to silently omitting inaccessible subtrees.
    raise error


def main(mode):
    if mode == 'backup':
        if any(BACKUP.iterdir()): raise ValueError('Backup destination must be empty')
        if any((ROOT / name / INCOMPLETE).exists() for name in VOLUMES):
            raise ValueError('Cannot back up an incomplete restore')
        manifest = {}
        for name in VOLUMES:
            target = BACKUP / (name + '.tar.gz')
            with tarfile.open(target, 'w:gz', dereference=True) as archive:
                # Disposable task trees may contain symlinks, FIFOs or sockets.
                # Preserve regular evidence; never restore live special files.
                add_regular_tree(archive, ROOT / name)
            sync_file(target)
            manifest[target.name] = checksum(target)
        atomic_manifest(manifest)
    elif mode == 'restore':
        manifest = json.loads((BACKUP / 'manifest.json').read_text('utf-8'))
        if not isinstance(manifest, dict): raise ValueError('Invalid backup manifest')
        # Validate all inputs before touching any destination volume.
        for name in VOLUMES:
            if any((ROOT / name).iterdir()): raise ValueError('Restore volume is not empty: ' + name)
            target = BACKUP / (name + '.tar.gz')
            if manifest.get(target.name) != checksum(target): raise ValueError('Backup checksum mismatch: ' + name)
            with tarfile.open(target) as archive:
                seen = set()
                for member in archive:
                    restore_filter(member, str(ROOT / name))
                    path = PurePosixPath(member.name)
                    if path in seen: raise ValueError('Backup contains a duplicate path')
                    seen.add(path)
        # A partial restore must remain unstartable. Create every guard before data.
        for name in VOLUMES:
            atomic_json(ROOT / name / INCOMPLETE, {'reason': 'restore has not completed'},
                        10001 if name == 'binshao_brain_data' else 0)
        atomic_json(ROOT / 'binshao_brain_data' / REVIEW,
                    {'reason': 'Volume restore requires review before resuming paid missions'}, 10001)
        for name in VOLUMES:
            # CHOWN is already granted. Own the pre-existing volume root before
            # tar restores mode/mtime; no extra FOWNER capability is needed.
            os.chown(ROOT / name, 0, 0)
            with tarfile.open(BACKUP / (name + '.tar.gz'), errorlevel=2) as archive:
                archive.extractall(ROOT / name, filter=restore_filter)
            uid = 10001 if name == 'binshao_brain_data' else 0
            for path in chain((ROOT / name,), (ROOT / name).rglob('*')): os.chown(path, uid, uid)
        jobs = ROOT / 'binshao_gateway_data' / 'jobs.json'
        if jobs.exists():
            data = json.loads(jobs.read_text('utf-8'))
            if not isinstance(data, dict) or any(not isinstance(job, dict) for job in data.values()):
                raise ValueError('Invalid restored gateway jobs')
            for job in data.values():
                if job.get('state') in {'queued', 'running'}:
                    job['state'] = 'interrupted'
                    job['detail'] = 'restore requires review; no automatic replay'
            atomic_json(jobs, data)
        for name in VOLUMES: sync_tree(ROOT / name)
        # Gateway is released last; brain still requires explicit review afterward.
        for name in ('binshao_brain_data', 'binshao_runs', 'binshao_gateway_data'):
            (ROOT / name / INCOMPLETE).unlink()
            sync_directory(ROOT / name)
    else:
        raise ValueError('Unknown archive mode')


if __name__ == '__main__': main(sys.argv[1])
