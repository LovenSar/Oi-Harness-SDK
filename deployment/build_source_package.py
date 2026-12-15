#!/usr/bin/env python3
"""Create a clean delivery folder; never overwrite an existing destination."""
import argparse
import json
import os
import shutil
import stat
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from harness.tools import verify_package as verifier

ROOT_FILES = ['gateway.py',
              'launcher_support.py', 'agent_broker.py', 'execution_gateway.py',
              'solve_one.sh', 'Dockerfile', 'compose.yaml', '.dockerignore', '.gitignore', '.gitattributes', '.env.example',
              'README.md']
BRAIN_FILES = ['app.py', 'Dockerfile', 'requirements-docker.txt', 'requirements-optional.txt', '.dockerignore', '.gitignore', 'LICENSE', 'README.md']
DIRECTORIES = ['deployment', 'harness/verification/tests', 'harness/knowledge', 'harness/tools', 'harness/verification/bench', 'harness/docs', 'harness/src', '.github',
               'harness/legacy_apps/brain/aovs', 'harness/legacy_apps/brain/tests', 'harness/legacy_apps/brain/examples']
KB_DIRECTORIES = ['knowledge_local/corpus']
KB_FILES = ['knowledge_local/index/knowledge.sqlite', 'knowledge_local/manifest.json']
BRAIN_DEPLOYMENT = ['access.py', 'container_entrypoint.py', 'healthcheck.py', 'profiles.json', 'profiles.example.json']
VENDOR_FILES = ['checksec.sh', 'interactsh-client.zip', 'nuclei-templates.tgz', 'nuclei.zip',
                'PayloadsAllTheThings.tgz', 'radare2.deb', 'rsactftool.tgz', 'SecLists.tgz', 'vulhub.tgz']
EXCLUDED_DIRECTORIES = ({'verification', 'secrets', 'backups', 'data', '_temp', 'logs',
                        'runs-native', 'runs-swarm', 'sub_agents'}
                       | {'runtime', 'test-artifacts'})
# Raw archive material under the knowledge framework is gitignored and stays
# out of the delivery; it is far too large to ship and is not a build input.
EXCLUDED_KNOWLEDGE_INPUTS = {'_source', '_incoming'}
EXCLUDED_FILES = verifier.RUNTIME_FILES | {'secrets.json', 'config-transaction.json',
                                         'manifest.json', 'delivery.json', 'radare2.tgz'}


def omit(relative):
    if verifier.cache_path(relative): return True
    if relative.parts[:3] == ('harness', 'tools', 'vendor'): return True
    if relative.parts[:4] == ('harness', 'tools', 'web_chat', 'state'): return True
    if relative.parts[:2] in (('docs', 'work'), ('docs', 'archive')): return True
    if relative.parts[:3] in (('harness', 'docs', 'work'), ('harness', 'docs', 'archive')): return True
    parts_to_check = relative.parts[2:] if relative.parts[:2] == ('harness', 'verification') else relative.parts
    if any(part.casefold() in EXCLUDED_DIRECTORIES for part in parts_to_check): return True
    # Scope the raw-archive filter to knowledge/ so generated KB artifacts that
    # happen to use the same directory names are still packaged.
    parts = relative.parts
    if parts[:3] in (('harness', 'knowledge', 'index'), ('harness', 'knowledge', 'views')): return True
    if (parts[:1] == ('knowledge',) or parts[:2] == ('harness', 'knowledge')) and any(
            part.casefold() in EXCLUDED_KNOWLEDGE_INPUTS for part in parts):
        return True
    name = relative.name.casefold()
    if name in EXCLUDED_FILES: return True
    if name.startswith('.env.') and name != '.env.example': return True
    return (relative.suffix.casefold() in {'.key', '.pem', '.p12', '.pfx', '.log', '.db', '.sqlite', '.sqlite3'}
            or any(name.endswith(suffix) for suffix in ('.db-wal', '.db-shm', '.sqlite-wal', '.sqlite-shm', '.sqlite3-wal', '.sqlite3-shm')))


def collect():
    """Validate every required input before creating the destination directory."""
    required = (ROOT_FILES + ['harness/legacy_apps/brain/' + name for name in BRAIN_FILES]
                + ['harness/legacy_apps/brain/deployment/' + name for name in BRAIN_DEPLOYMENT]
                + ['harness/tools/vendor/' + name for name in VENDOR_FILES])
    selected = {}
    for name in required:
        metadata = verifier.safe_path(SOURCE, Path(name))
        if not stat.S_ISREG(metadata.st_mode): raise ValueError('Required file is not regular: ' + name)
        selected[name] = metadata
    for name in DIRECTORIES:
        if not stat.S_ISDIR(verifier.safe_path(SOURCE, Path(name)).st_mode):
            raise ValueError('Required directory is not a directory: ' + name)
        for relative, path in verifier.walk_files(SOURCE, Path(name), skip=omit):
            selected[relative] = verifier.safe_metadata(path)
    # Generated KB artifacts are build inputs, not source files omitted by the
    # generic .sqlite filter.  They stay outside Git but must travel with the
    # delivery package so the champion image can COPY them.
    for name in KB_FILES:
        metadata = verifier.safe_path(SOURCE, Path(name))
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError('Required KB artifact is not a regular file: ' + name)
        selected[name] = metadata
    for name in KB_DIRECTORIES:
        if not stat.S_ISDIR(verifier.safe_path(SOURCE, Path(name)).st_mode):
            raise ValueError('Required KB directory is not a directory: ' + name)
        for relative, path in verifier.walk_files(SOURCE, Path(name), skip=omit):
            selected[relative] = verifier.safe_metadata(path)
    return selected


def package(destination):
    destination = destination.expanduser().absolute()
    # Only the packaged contents need link-free metadata. Output ancestors are
    # followed instead: macOS /var and /tmp are system symlinks and Windows may
    # route output through junctions. Each ancestor still has to be a directory.
    for parent in reversed(destination.parents):
        if not parent.is_dir():
            raise ValueError('Destination parent is not a directory: ' + str(parent))
    try:
        destination.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('Destination must not already exist')
    destination = destination.resolve()
    source = SOURCE.resolve()
    if destination == source or source in destination.parents:
        raise ValueError('Destination must be separate from the working tree')
    selected = collect()
    destination.mkdir(parents=False, exist_ok=False)
    for name, metadata in sorted(selected.items()):
        relative = Path(name)
        verifier.safe_path(SOURCE, relative)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        # Open no-follow and compare the collected identity before reading bytes.
        with verifier.regular_stream(SOURCE / relative, metadata) as source_file, target.open('xb') as output:
            shutil.copyfileobj(source_file, output)
        os.chmod(target, stat.S_IMODE(metadata.st_mode) & 0o777)
        os.utime(target, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    report = {'source_directory': str(SOURCE), 'delivery_directory': str(destination),
              'omitted': ['runtime state and credentials', 'language and tool caches', 'historical deployment scripts',
                          'old release manifests and verification reports', 'brain legacy/research archives',
                          'unused vendor resources'],
              'note': 'Build resources are retained. Historical research required by sample import lives in harness/legacy_apps/brain/examples/reference_material.'}
    (destination / 'DELIVERY.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), 'utf-8')
    collected = list(verifier.files(destination))
    manifest = {name: verifier.checksum(path) for name, path in collected}
    (destination / 'MANIFEST.json').write_text(json.dumps({'schema': 1, 'sha256': manifest}, ensure_ascii=False, indent=2), 'utf-8')
    print(json.dumps({'destination': str(destination), 'files': len(manifest),
                      'bytes': sum(path.stat().st_size for _, path in collected)}, ensure_ascii=False))
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    package(parser.parse_args().destination)


if __name__ == '__main__': main()
