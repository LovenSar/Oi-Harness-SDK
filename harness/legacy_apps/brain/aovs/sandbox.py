"""Run model code in a separate, disposable Docker container.

There is no same-user subprocess fallback: Python audit hooks cannot isolate
arbitrary Python from the service's files, credentials or native extensions.
"""
from __future__ import annotations
import os
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
import base64
from pathlib import Path
from .util import AppError, integer, require_text, safe_workspace_path

OUTPUT_CAP = 100_000
WORKSPACE_CAP = 32 * 1024 * 1024
# Operators pin this image in the deployment environment; API callers cannot
# override it through /execute payloads.
IMAGE = os.environ.get("AOVS_SANDBOX_IMAGE", "python:3.12-slim")


def remote_python(files, code, timeout=90):
    """Send an already captured snapshot through the fixed-policy gateway."""
    from .champion import champion_settings, champion_request
    require_text(code, 'code', 100000)
    timeout = integer(timeout, 'timeout_seconds', 5, 180)
    if len(files) > 200 or sum(len(raw) for raw in files.values()) > 4 * 1024 * 1024:
        raise AppError('远程执行工作区超过4MB或200文件上限', 413)
    url, token = champion_settings()
    result = champion_request(url, token, 'POST', '/execute',
        {'code': code, 'timeout_seconds': timeout,
         'files': {name: base64.b64encode(raw).decode('ascii') for name, raw in files.items()}}, timeout=timeout + 40)
    # JSON booleans compare equal to 0/1 in Python; never let a malformed exit
    # code or flag certify a protected test run as successful.
    if (not isinstance(result, dict) or type(result.get('exit_code')) is not int
            or not -(2**31) <= result['exit_code'] < 2**31
            or type(result.get('timed_out')) is not bool or type(result.get('truncated')) is not bool
            or not isinstance(result.get('output'), str) or len(result['output']) > OUTPUT_CAP):
        raise AppError('执行网关响应结构无效', 502, 'protocol')
    return result


def snapshot_files(root, prefix=''):
    files = {};total = 0
    for path in sorted(Path(root).rglob('*')):
        if path.is_symlink():
            raise AppError('执行快照不允许符号链接')
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            safe_workspace_path(root, relative)
            with path.open('rb') as stream:
                raw = stream.read(4 * 1024 * 1024 + 1)
            total += len(raw)
            if total > 4 * 1024 * 1024 or len(files) >= 200:
                raise AppError('远程执行工作区超过4MB或200文件上限', 413)
            files[prefix + relative] = raw
    return files


def _kill_tree(proc):
    try:
        if os.name != 'nt':
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, OSError):
        pass


def run_python(tools, rid, code, timeout_seconds=60):
    require_text(code, 'code', 100000)
    timeout = integer(timeout_seconds, 'timeout_seconds', 5, 180)
    if os.environ.get('AOVS_EXECUTION_GATEWAY') == '1':
        run = tools.store.run(rid)
        pid = run['project_id']
        return remote_python(snapshot_files(tools.workspace.root(pid)), code, timeout)
    docker = shutil.which('docker')
    if not docker:
        raise AppError('代码执行需要独立 Docker 容器；当前环境无 Docker，拒绝在服务进程身份下执行。',
                       409, 'sandbox_unavailable')
    try:
        probe = subprocess.run([docker, 'image', 'inspect', IMAGE], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AppError('Docker 不可用；未执行代码。', 409, 'sandbox_unavailable') from exc
    if probe.returncode:
        raise AppError('Docker 中缺少配置的沙箱镜像；请由管理员预先准备镜像。', 409, 'sandbox_unavailable')
    run = tools.store.run(rid)
    pid = run['project_id']
    started = time.monotonic()
    name = 'aovs-code-' + uuid.uuid4().hex
    temp_root = os.environ.get('AOVS_SANDBOX_ROOT')
    if temp_root:
        Path(temp_root).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aovs-exec-', dir=temp_root) as td:
        root = Path(td)
        bundle = root / 'bundle'
        workspace = bundle / 'workspace'
        workspace.mkdir(parents=True)
        total = 0
        for item in tools.workspace.files(pid):
            source = safe_workspace_path(tools.workspace.root(pid), item['path'])
            total += source.stat().st_size
            if total > WORKSPACE_CAP:
                raise AppError('沙箱工作区超过32MB上限', 413)
            target = safe_workspace_path(workspace, item['path'])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o644)
        script = bundle / 'code.py'
        script.write_text(code, encoding='utf-8')
        for path in [bundle, *bundle.rglob('*')]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        mount = f'type=bind,source={bundle},target=/sandbox,readonly'
        if os.environ.get('CORTEX_RUNS_VOLUME'):
            relative = bundle.resolve().relative_to(Path(os.environ['CORTEX_RUNS_DIR']).resolve()).as_posix()
            mount = f'type=volume,source={os.environ["CORTEX_RUNS_VOLUME"]},target=/sandbox,volume-subpath={relative},readonly'
        cmd = [docker, 'run', '--pull=never', '--rm', '--name', name, '--init', '--log-driver=none', '--label=aovs.managed=sandbox',
               '--label=aovs.stack=' + os.environ.get('CORTEX_STACK_ID', 'binshao'),
               '--network=none', '--read-only', '--user=65534:65534', '--cap-drop=ALL',
               '--security-opt=no-new-privileges', '--pids-limit=32', '--memory=256m', '--cpus=1',
               '--tmpfs', '/tmp:rw,noexec,nosuid,size=32m',
               '--mount', mount,
               '--workdir=/sandbox', IMAGE, 'python', '-I', '/sandbox/code.py']
        log = root / 'output.log'
        proc = None
        timed_out = False
        kwargs = {'start_new_session': True} if os.name != 'nt' else {}
        try:
            with log.open('wb') as out:
                proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, **kwargs)
                deadline = time.monotonic() + timeout
                while proc.poll() is None:
                    if time.monotonic() >= deadline or log.stat().st_size > OUTPUT_CAP:
                        timed_out = time.monotonic() >= deadline
                        _kill_tree(proc)
                        break
                    time.sleep(0.05)
                proc.wait(timeout=10)
        finally:
            if proc is not None and proc.poll() is None:
                _kill_tree(proc)
                proc.wait(timeout=10)
            # Killing the CLI does not necessarily stop the daemon-owned container.
            try:
                subprocess.run([docker, 'rm', '-f', name], capture_output=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
        with log.open('rb') as stream:
            raw = stream.read(OUTPUT_CAP + 1)
        return {'exit_code': proc.returncode, 'timed_out': timed_out,
                'truncated': len(raw) > OUTPUT_CAP, 'output': raw[:OUTPUT_CAP].decode('utf-8', 'replace'),
                'files': [], 'duration_seconds': round(time.monotonic() - started, 2),
                'note': '独立容器；无网络/服务密钥挂载；./workspace 为只读副本；临时写入使用 /tmp，结果请打印。'}
