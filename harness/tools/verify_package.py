#!/usr/bin/env python3
"""Verify the delivered file manifest. This checks integrity, not authorship."""
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
CACHE_DIRECTORIES = {'__pycache__', '.ruff_cache', '.pytest_cache', '.hypothesis', '.git', '.venv', 'node_modules'}
# Top-level runtime directories that never belong to a delivery. Packaging
# keeps its own set below because knowledge_local is a required build input
# for the champion image even though it is not a source file.
RUNTIME_DIRECTORIES = {'verification', 'secrets', 'backups', 'data', '_temp', 'knowledge_local', 'logs',
                       'runs-native', 'runs-swarm', 'sub_agents'}
# Raw or in-flight inputs that may appear under any tracked directory.
NESTED_RUNTIME_DIRECTORIES = {'_source', '_incoming'}
RUNTIME_FILES = {'.env', 'release-lock.json', 'token.txt', 'gateway.env', 'gateway.pid',
                 'gateway.log', 'gateway.lock', 'jobs.json', 'model-call-ledger.json', '.release-operation.lock'}


def safe_metadata(path):
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & 0x400:
        raise ValueError('Links and reparse points are not allowed: ' + str(path))
    if not stat.S_ISREG(metadata.st_mode) and not stat.S_ISDIR(metadata.st_mode):
        raise ValueError('Special files are not allowed: ' + str(path))
    return metadata


def safe_path(root, relative=Path('.')):
    """Check each ancestor before descending; resolving first would hide junctions."""
    current = root
    metadata = safe_metadata(current)
    for part in relative.parts:
        if not stat.S_ISDIR(metadata.st_mode): raise ValueError('Expected directory: ' + str(current))
        current = current / part
        metadata = safe_metadata(current)
    return metadata


@contextmanager
def regular_stream(path, expected=None):
    expected = expected or safe_metadata(path)
    if not stat.S_ISREG(expected.st_mode): raise ValueError('Expected regular file: ' + str(path))
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0)
                         | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(descriptor, 'rb') as stream:
        actual = os.fstat(stream.fileno())
        if (not stat.S_ISREG(actual.st_mode)
                or (actual.st_dev, actual.st_ino, actual.st_size, actual.st_mtime_ns)
                != (expected.st_dev, expected.st_ino, expected.st_size, expected.st_mtime_ns)):
            raise ValueError('File changed while collecting package: ' + str(path))
        yield stream
        final = os.fstat(stream.fileno())
        if (final.st_size, final.st_mtime_ns) != (expected.st_size, expected.st_mtime_ns):
            raise ValueError('File changed while reading package: ' + str(path))


def checksum(path):
    with regular_stream(path) as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def cache_path(relative):
    return any(part in CACHE_DIRECTORIES for part in relative.parts) or relative.suffix in {'.pyc', '.pyo'}


def ignored_verification_path(relative, path=None):
    if cache_path(relative): return True
    # Secrets and local runtime artifacts never belong in a verified manifest.
    name = relative.name.casefold()
    if name == '.env' or (name.startswith('.env.') and name != '.env.example'): return True
    if relative.suffix.casefold() in {'.log', '.db', '.sqlite', '.sqlite3'}:
        return True
    if any(name.endswith(suffix) for suffix in (
            '.db-wal', '.db-shm', '.sqlite-wal', '.sqlite-shm', '.sqlite3-wal', '.sqlite3-shm')):
        return True
    if relative.parts[:3] == ('harness', 'src', 'oi_sdk.egg-info'): return True
    if relative.parts[:2] in (('docs', 'work'), ('docs', 'archive')): return True
    if relative.parts[:3] in (('harness', 'docs', 'work'), ('harness', 'docs', 'archive')): return True
    # TLC state dumps, temporary models and downloaded formal tools are not source.
    if relative.parts[:2] in (('specs', 'states'), ('specs', 'backups')): return True
    if relative.parts[:2] == ('specs', 'tools') and relative.suffix == '.jar': return True
    if relative.parts[:4] in (('harness', 'verification', 'specs', 'states'), ('harness', 'verification', 'specs', 'backups')): return True
    if relative.parts[:4] == ('harness', 'verification', 'specs', 'tools') and relative.suffix == '.jar': return True
    if relative.parts[0] in RUNTIME_DIRECTORIES: return True
    if any(part in NESTED_RUNTIME_DIRECTORIES for part in relative.parts): return True
    if relative.parts[:3] in (('harness', 'knowledge', 'index'), ('harness', 'knowledge', 'views')): return True
    if relative.parts[0] == 'vendor' and _is_ignored_vendor(relative, path): return True
    if relative.parts[:4] == ('harness', 'tools', 'web_chat', 'state'): return True
    if relative.parts[:3] == ('harness', 'tools', 'vendor') and _is_ignored_vendor(Path(*relative.parts[2:]), path): return True
    # MANIFEST.json describes the delivery, so it cannot appear in itself.
    return relative.as_posix() == 'MANIFEST.json' or (
        len(relative.parts) == 1 and relative.name in RUNTIME_FILES)


# The vendored toolkit keeps docs, manifests and install scripts in Git while
# downloaded archives, packages, wordlists and build leftovers stay ignored.
# Archives are recognised by size so that tiny fixtures named *.tgz are still
# hashed: every real download here is far larger than the threshold.
VENDOR_IGNORED_DIRECTORIES = {'packages', 'wordlists', 'stale'}
VENDOR_ARCHIVE_SUFFIXES = ('.zip', '.tar', '.tar.gz', '.tar.xz', '.tar.bz2', '.tgz', '.7z',
                           '.gz', '.xz', '.bz2', '.zst', '.deb', '.rpm', '.jar', '.whl',
                           '.gem', '.so', '.dll', '.exe', '.class', '.bin', '.img', '.iso')
VENDOR_LARGE_ARCHIVE_BYTES = 8 * 1024 * 1024
# Archives Dockerfile COPYs that are gitignored because of their size. They
# travel in the delivery package (see build_source_package.VENDOR_FILES) but
# cannot be listed in the source manifest, since a clone does not contain them.
VENDOR_UNTRACKED_ARCHIVES = {'PayloadsAllTheThings.tgz', 'rsactftool.tgz'}


def _is_ignored_vendor(relative, path=None):
    if any(part in VENDOR_IGNORED_DIRECTORIES for part in relative.parts[1:-1]):
        return True
    if len(relative.parts) == 2 and relative.name in VENDOR_UNTRACKED_ARCHIVES:
        return True
    if not relative.name.casefold().endswith(VENDOR_ARCHIVE_SUFFIXES):
        return False
    if path is None:
        return False
    try:
        return path.stat().st_size >= VENDOR_LARGE_ARCHIVE_BYTES
    except OSError:
        return False


def _call_skip(skip, child, path):
    """Support both one-argument and two-argument skip predicates."""
    try:
        return skip(child, path)
    except TypeError:
        return skip(child)


def walk_files(root, relative=Path('.'), skip=lambda _: False):
    directory = root / relative
    if not stat.S_ISDIR(safe_path(root, relative).st_mode):
        raise ValueError('Expected directory: ' + str(directory))
    for path in sorted(directory.iterdir()):
        child = path.relative_to(root)
        metadata = safe_metadata(path)
        # Even ignored paths cannot disguise an external junction or special file.
        if stat.S_ISDIR(metadata.st_mode):
            if _call_skip(skip, child, path): continue
            yield from walk_files(root, child, skip)
        else:
            if _call_skip(skip, child, path): continue
            yield child.as_posix(), path


def files(root=None):
    yield from walk_files(ROOT if root is None else root, skip=ignored_verification_path)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result: raise ValueError('Duplicate manifest key: ' + key)
        result[key] = value
    return result


def read_manifest():
    safe_path(ROOT)
    with regular_stream(ROOT / 'MANIFEST.json') as stream:
        manifest = json.load(stream, object_pairs_hook=unique_object)
    if (not isinstance(manifest, dict) or type(manifest.get('schema')) is not int or manifest['schema'] != 1
            or not isinstance(manifest.get('sha256'), dict)):
        raise ValueError('Unsupported or malformed manifest')
    for name, digest in manifest['sha256'].items():
        path = PurePosixPath(name)
        if (not name or not path.parts or path.is_absolute() or '..' in path.parts or '\\' in name
                or path.as_posix() != name or ':' in name or ignored_verification_path(path)):
            raise ValueError('Invalid manifest path: ' + name)
        if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ValueError('Invalid SHA-256 digest: ' + name)
    return manifest['sha256']


def main():
    try:
        expected = read_manifest()
        current = {name: checksum(path) for name, path in files()}
    except (OSError, ValueError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        return 1
    changed = sorted(k for k in expected if current.get(k) != expected[k])
    extra = sorted(set(current) - set(expected))
    if changed or extra:
        print(json.dumps({'changed_or_missing': changed, 'unexpected': extra}, ensure_ascii=False, indent=2))
        return 1
    print(f'PASS: {len(current)} files verified')
    return 0


if __name__ == '__main__': sys.exit(main())
