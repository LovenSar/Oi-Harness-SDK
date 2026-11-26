"""Champion solver delegation: HTTP client to the host-side champion gateway.

The workbench container deliberately has no docker socket (sandbox boundary),
so delegated solving goes through a token-authenticated gateway service on the
Docker host that runs the champion solver container per job. Every delegation
and status poll is recorded as a ctfy_champion_run research object. Flags stay
platform-authoritative: the gateway reports what the champion submitted, never
what the model claims.
"""
from __future__ import annotations
import http.client
import ipaddress
import json
import os
import re
import time
import socket
from pathlib import Path
from urllib.parse import urlsplit

from .util import AppError, dumps, integer

HELP = {
    'solve': {'challenge_id': '题目ID', 'timeout': '可选秒数 300—7200，默认 1500', 'tier': '可选预算档位 0—3'},
    'status': {'job_id': '网关任务 ID'},
    'jobs': {},
    'health': {},
    'cancel': {'job_id': '网关任务 ID'},
    'knowledge': {},
    'curate': {'techniques': '可选数组 [{pattern, worked}]', 'credentials': '可选数组 [{challenge, value}]',
               'failed': '可选数组 [{challenge, approaches}]'},
}
OPTIONAL = {'solve': {'timeout', 'tier'}, 'curate': {'techniques', 'credentials', 'failed'}}

JOB_ID_RE = re.compile(r'^job-[A-Za-z0-9-]{1,60}$')
CHAL_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,120}$')


def champion_settings() -> tuple[str, str]:
    token = os.getenv('AOVS_CHAMPION_TOKEN', '')
    filename = os.getenv('AOVS_CHAMPION_TOKEN_FILE', '')
    if not token and filename:
        try: token = Path(filename).read_text(encoding='utf-8').strip()
        except OSError as exc: raise AppError('无法读取冠军网关令牌文件', 400, 'credential') from exc
    return os.getenv('AOVS_CHAMPION_URL', ''), token


def champion_request(url: str, token: str, method: str, path: str, body: dict | None = None,
                     timeout: int = 30) -> dict:
    if not url:
        raise AppError('未配置冠军网关（AOVS_CHAMPION_URL）', 400, 'credential')
    if not token:
        raise AppError('未配置冠军网关令牌（AOVS_CHAMPION_TOKEN）', 400, 'credential')
    base = urlsplit(url if '//' in url else 'http://' + url)
    if (base.scheme not in {'http', 'https'} or not base.hostname or base.username or base.password
            or base.path not in {'', '/'} or base.query or base.fragment):
        raise AppError('冠军网关 URL 无效')
    host = base.hostname
    # The gateway is a host-local trust boundary: only loopback or private networks.
    try:
        ip = ipaddress.ip_address(host)
        allowed = ip.is_loopback or ip.is_private
    except ValueError:
        allowed = host in {'localhost', 'gateway'}
        if host == 'gateway':
            try:
                addresses = {row[4][0] for row in socket.getaddrinfo(host, base.port or 8780, type=socket.SOCK_STREAM)}
            except OSError as exc:
                raise AppError('无法解析冠军网关服务地址', 502, 'network') from exc
            if not addresses or any(not ipaddress.ip_address(ip).is_private for ip in addresses):
                raise AppError('gateway 服务名必须解析至内网地址')
            host = sorted(addresses)[0]
    if not allowed:
        raise AppError('冠军网关地址必须是回环或内网地址')
    if path not in {'/solve', '/health', '/jobs', '/knowledge', '/curate', '/list', '/execute'} and not re.fullmatch(r'/jobs/job-[A-Za-z0-9-]{1,60}(?:/cancel)?', path):
        raise AppError('冠军网关路径无效')
    cls = http.client.HTTPSConnection if base.scheme == 'https' else http.client.HTTPConnection
    if base.scheme == 'https' and base.hostname == 'gateway':
        raise AppError('内部 gateway 服务使用 HTTP；HTTPS 请使用精确地址及有效证书')
    conn = cls(host, base.port or (443 if base.scheme == 'https' else 80), timeout=timeout)
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
    data = None
    if body is not None:
        data = dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(20 * 1024 * 1024 + 1)
        if len(raw) > 20 * 1024 * 1024:
            raise AppError('冠军网关响应超过20MB上限', 502, 'response_too_large')
        if resp.status >= 300:
            detail = raw[:600].decode('utf-8', 'replace')
            code = 'credential' if resp.status == 401 else f'http_{resp.status}'
            raise AppError(f'冠军网关 HTTP {resp.status}: {detail}', 502, code)
        if not raw:
            raise AppError('冠军网关空响应', 502, 'protocol')
        value = json.loads(raw.decode('utf-8'))
        if not isinstance(value, dict):
            raise AppError('冠军网关返回非 JSON 对象', 502, 'protocol')
        return value
    except (OSError, http.client.HTTPException) as exc:
        raise AppError(f'冠军网关网络请求失败: {exc}', 502, 'network') from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError('冠军网关响应非 UTF-8 JSON', 502, 'protocol') from exc
    finally:
        conn.close()


def _check_job_id(value) -> str:
    value = str(value or '')
    if not JOB_ID_RE.match(value):
        raise AppError('job_id 格式无效')
    return value


def dispatch(tools, rid, action, payload, opid):
    s = tools.store
    r = s.run(rid)
    pid = r['project_id']
    url, token = champion_settings()
    if action == 'help':
        return {'actions': HELP, 'configured': bool(url and token),
                'note': '把题目委托给冠军容器执行（宿主网关排队，单工作线程）。'
                        'solve 后用 status 轮询；knowledge 读取跨题共享记忆，curate 把你的分析'
                        '结论注入共享记忆（成为后续每题的种子上下文）；结果以平台提交为准，'
                        '不由模型自封。'}
    if action not in HELP:
        raise AppError('未知 champion 动作；先 action=help')
    if not isinstance(payload, dict):
        raise AppError('payload 必须为 JSON 对象')
    expected = set(HELP[action]) - OPTIONAL.get(action, set())
    optional = set(HELP[action]) & OPTIONAL.get(action, set())
    if set(payload) - set(HELP[action]) or expected - set(payload):
        # Teaching error: inline the exact schema so the model self-corrects in one round-trip.
        raise AppError('champion ' + action + ' 字段不匹配：需要 ' + dumps(sorted(expected)) +
                       '，可选 ' + dumps(sorted(optional)) + '；收到 ' + dumps(sorted(payload))[:200])

    if action == 'solve':
        chal = str(payload.get('challenge_id', ''))
        if not CHAL_ID_RE.fullmatch(chal) or chal in {'.', '..'} or chal.endswith('.'):
            raise AppError('challenge_id 含非法字符')
        timeout = integer(payload.get('timeout', 1500), 'timeout', 300, 7200)
        tier = integer(payload.get('tier', 0), 'tier', 0, 3)
        data = champion_request(url, token, 'POST', '/solve',
                                {'challenge_id': chal, 'timeout': timeout, 'tier': tier}, timeout=60)
        try:
            job_id = _check_job_id(data.get('job_id'))
        except AppError as exc:
            exc.side_effect_unknown = True
            raise
        try:
            record = s.put_object(pid, 'ctfy_champion_run',
                                  {'challenge_id': chal, 'job_id': job_id,
                                   'state': data.get('state'), 'timeout': timeout,
                                   'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
                                   'semantics': 'gateway_reported'},
                                  rid, 'reported', opid or None)
        except Exception as exc:
            exc.side_effect_unknown = True
            raise
        return {'job_id': job_id, 'state': data.get('state'), 'object_id': record['id'],
                'note': '任务已入队。单工作线程顺序执行；用 action=status 轮询 job_id，'
                        '完成态含平台确认的解题结果。'}
    if action == 'status':
        jid = _check_job_id(payload.get('job_id'))
        data = champion_request(url, token, 'GET', '/jobs/' + jid, timeout=30)
        for o in s.objects(pid, 'ctfy_champion_run'):
            if o['body'].get('job_id') == jid:
                s.put_object(pid, 'ctfy_champion_run',
                             {**o['body'], 'state': data.get('state'),
                              'result': data.get('result'),
                              'blackboard_digest': data.get('blackboard_digest'),
                              'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S')},
                             rid, 'reported', o['id'])
                break
        return data
    if action == 'jobs':
        return champion_request(url, token, 'GET', '/jobs', timeout=30)
    if action == 'health':
        return champion_request(url, token, 'GET', '/health', timeout=15)
    if action == 'knowledge':
        data = champion_request(url, token, 'GET', '/knowledge', timeout=15)
        return {'knowledge': data,
                'note': '这是跨题共享记忆（自动收割黑板 + 模型策展）。solve 前可用它判断哪些技术'
                        '在同类题上成功过；curate 可把你的分析结论注入，成为后续每题的种子上下文。'}
    if action == 'curate':
        if any(not isinstance(v, list) for v in payload.values()):
            raise AppError('curate 的每个字段必须为数组')
        body = {k: v for k, v in payload.items() if isinstance(v, list)}
        if not body:
            raise AppError('curate 至少需要一个数组字段：techniques/credentials/failed')
        data = champion_request(url, token, 'POST', '/knowledge', body, timeout=30)
        try:
            s.put_object(pid, 'ctfy_champion_knowledge',
                         {'merged': data.get('merged'), 'curated': body,
                          'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'semantics': 'model_curated'},
                         rid, 'reported', opid or None)
        except Exception as exc:
            exc.side_effect_unknown = True
            raise
        return {'merged': data.get('merged'),
                'note': '已注入共享记忆（去重合并）；下一道题的 context_seed 会带上你的结论。'}
    if action == 'cancel':
        jid = _check_job_id(payload.get('job_id'))
        return champion_request(url, token, 'POST', '/jobs/' + jid + '/cancel', {}, timeout=30)
    raise AppError('champion 动作未实现')
