from __future__ import annotations
import http.client
import ipaddress
import json
import socket
import ssl
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from datetime import datetime,timezone
from urllib.parse import quote,urljoin,urlsplit,urlunsplit
from .http_transport import NoRedirect,_Deadline,_opener
from .util import AppError,dumps

MAX_RESPONSE = 20 * 1024 * 1024

def _response_bytes(response, limit, deadline, *, truncate=False):
    """Bound body reads by bytes and remaining time, including HTTP error bodies."""
    # urllib wraps HTTP errors around the original HTTPResponse. Its buffered
    # stream owns the socket once the connection has returned the response.
    raw_response=response.fp if isinstance(response,urllib.error.HTTPError) else response
    chunks=[];total=0
    while True:
        remaining=deadline-time.monotonic()
        if remaining<=0:raise AppError("响应读取超时；提供方是否计费未知",504,"timeout")
        # read1 may consume Content-Length and close the underlying socket.
        stream=getattr(raw_response,'fp',None)
        sock=getattr(getattr(stream,'raw',None),'_sock',None)
        if sock is not None:sock.settimeout(remaining)
        try:part=response.read1(min(65536,limit-total+(0 if truncate else 1)))
        except (TimeoutError,socket.timeout) as exc:
            raise AppError("响应读取超时；提供方是否计费未知",504,"timeout") from exc
        if time.monotonic()>=deadline:raise AppError("响应读取超时；提供方是否计费未知",504,"timeout")
        if not part:break
        total+=len(part)
        if total>limit:raise AppError("模型响应超过20MB上限",502,"response_too_large")
        chunks.append(part)
        if truncate and total==limit:break
    return b''.join(chunks)


def json_request(url: str, body: dict | None, headers: dict | None = None, timeout: int = 180,
                 *, cancel_event=None) -> dict:
    """Configured provider request. Redirects never forward a credential to another origin."""
    if type(timeout) not in {int,float} or not 0<timeout<float('inf'):
        raise AppError('请求超时必须为正有限秒数')
    req=urllib.request.Request(url,data=dumps(body).encode() if body is not None else None,
        headers={"Content-Type":"application/json","Accept":"application/json","User-Agent":"AOVS-Workbench/0.4",**(headers or {})},
        method="POST" if body is not None else "GET")
    with _Deadline(timeout, cancel_event) as deadline:
        try:
            with _opener(deadline).open(req,timeout=deadline.remaining()) as response:
                data=json.loads(_response_bytes(response,MAX_RESPONSE,deadline.end).decode("utf-8"))
                deadline.remaining()
                if not isinstance(data,dict):raise AppError("接口没有返回 JSON 对象",502,"protocol")
                return data
        except urllib.error.HTTPError as exc:
            try:
                detail=_response_bytes(exc,4096,deadline.end,truncate=True).decode("utf-8","replace")
            except (AppError,OSError,http.client.HTTPException):
                # Keep the authoritative HTTP status and Retry-After even when the
                # optional diagnostic body stalls, disconnects, or is malformed.
                detail="错误响应正文未完整读取"
            finally:
                exc.close()
            reason={400:"请求参数或上下文不受支持",401:"API 密钥无效",403:"无访问权限",404:"端点或模型不存在",429:"限流或配额不足"}.get(exc.code,"接口错误")
            error=AppError(f"HTTP {exc.code} {reason}: {detail}",502,f"http_{exc.code}")
            retry=exc.headers.get("Retry-After","") if exc.headers else ""
            try:error.retry_after_seconds=max(0,float(retry))
            except ValueError:
                try:
                    date=parsedate_to_datetime(retry)
                    if date.tzinfo is None:date=date.replace(tzinfo=timezone.utc)
                    error.retry_after_seconds=max(0,(date-datetime.now(timezone.utc)).total_seconds())
                except (TypeError,ValueError,OverflowError):error.retry_after_seconds=None
            raise error from exc
        except (urllib.error.URLError,OSError,http.client.HTTPException) as exc:
            try:deadline.remaining()
            except TimeoutError:
                if deadline.cancelled:
                    raise AppError('请求已取消；提供方执行/计费状态未知',409,'cancelled') from exc
                raise AppError('请求达到时间上限；提供方执行/计费状态可能未知',504,'timeout') from exc
            if isinstance(exc,TimeoutError) or isinstance(getattr(exc,'reason',None),TimeoutError):
                raise AppError('请求达到时间上限；提供方执行/计费状态可能未知',504,'timeout') from exc
            raise AppError(f"网络请求失败；提供方执行/计费状态可能未知: {exc}",502,"network") from exc
        except (UnicodeDecodeError,json.JSONDecodeError) as exc:
            try:deadline.remaining()
            except TimeoutError:
                if deadline.cancelled:
                    raise AppError('请求已取消；提供方执行/计费状态未知',409,'cancelled') from exc
                raise AppError('请求达到时间上限；提供方执行/计费状态可能未知',504,'timeout') from exc
            raise AppError("接口返回非 JSON；检查 Base URL、代理和网关",502,"protocol") from exc


def public_addresses(host: str,port: int) -> list[str]:
    try:
        infos=socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)
    except OSError as exc:
        raise AppError(f"DNS 解析失败: {exc}",502,"dns") from exc
    addresses=list(dict.fromkeys(i[4][0] for i in infos))
    if not addresses:raise AppError("地址没有 DNS 结果")
    for raw in addresses:
        ip=ipaddress.ip_address(raw.split("%")[0])
        if isinstance(ip,ipaddress.IPv6Address) and ip.ipv4_mapped:ip=ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise AppError("资料抓取仅允许公共互联网地址，拒绝内网/回环/链路本地地址",403,"network_policy")
    return addresses


def _connect_pinned(ip,port,deadline):
    # Connect to the validated numeric address directly, without proxy handling
    # or a second name resolution that could return a different address.
    address=ipaddress.ip_address(ip)
    family=socket.AF_INET6 if address.version==6 else socket.AF_INET
    target=(str(address),port,0,0) if address.version==6 else (str(address),port)
    sock=socket.socket(family,socket.SOCK_STREAM)
    try:
        deadline.track(sock)
        sock.connect(target)
        deadline.remaining()
        return sock
    except BaseException:
        sock.close()
        raise


class PinnedHTTP(http.client.HTTPConnection):
    def __init__(self,host: str,port: int,ip: str,deadline):
        super().__init__(host,port,timeout=deadline.remaining())
        self.ip,self.deadline=ip,deadline
    def connect(self):
        self.sock=_connect_pinned(self.ip,self.port,self.deadline)


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self,host: str,port: int,ip: str,deadline):
        super().__init__(host,port,timeout=deadline.remaining(),context=ssl.create_default_context())
        self.ip,self.deadline=ip,deadline
    def connect(self):
        raw=_connect_pinned(self.ip,self.port,self.deadline)
        try:
            self.sock=self._context.wrap_socket(raw,server_hostname=self.host,do_handshake_on_connect=False)
            self.deadline.track(self.sock)
            self.sock.do_handshake()
            self.deadline.remaining()
        except BaseException:
            raw.close();self.close();raise


def fetch_public(url: str,timeout: int = 25,limit: int = 8*1024*1024) -> tuple[str,str,bytes]:
    """Public GET only. Pins the validated address; validates every redirect, never adds API keys.

    This deliberately bypasses HTTP(S)_PROXY for evidence downloads to avoid moving SSRF
    enforcement to an unknown proxy. Model requests still honour Python's proxy settings.
    """
    if type(timeout) not in {int,float} or not 0<timeout<float('inf'):
        raise AppError('抓取超时必须为正有限秒数')
    if type(limit) is not int or limit<1:raise AppError('下载上限必须为正整数字节数')
    with _Deadline(timeout) as deadline:
        try:
            for _ in range(6):
                u=urlsplit(url)
                if u.scheme not in {"http","https"} or not u.hostname or u.username or u.password:
                    raise AppError("资料 URL 必须是无凭据的 HTTP(S) 公共地址")
                if u.fragment:u=u._replace(fragment="")
                try:port=u.port or (443 if u.scheme=="https" else 80)
                except ValueError:raise AppError("URL 端口不合法")
                if port not in {80,443}:raise AppError("资料抓取只允许80/443端口",403)
                host=u.hostname.encode("idna").decode("ascii")
                addresses=public_addresses(host,port)
                deadline.remaining()
                conn=(PinnedHTTPS if u.scheme=="https" else PinnedHTTP)(host,port,addresses[0],deadline)
                path=quote(u.path or "/",safe="/%:@!$&'()*+,;=-._~")
                if u.query:path+="?"+quote(u.query,safe="%=&?/:+;,!$'()*@-._~")
                try:
                    conn.request("GET",path,headers={"User-Agent":"AOVS-ResearchWorkbench/0.1 (read-only research fetch)","Accept-Encoding":"identity","Accept":"text/html,text/plain,application/pdf,application/xml,application/json;q=0.8"})
                    with conn.getresponse() as response:
                        deadline.remaining()
                        if response.status in {301,302,303,307,308}:
                            location=response.getheader("Location")
                            if not location:raise AppError("重定向缺少 Location",502)
                            url=urljoin(url,location)
                            continue
                        if response.status!=200:raise AppError(f"资料服务器返回 HTTP {response.status}",502,"fetch_http")
                        ct=response.getheader("Content-Type","application/octet-stream")
                        if response.getheader("Content-Encoding","identity").lower() not in {"","identity"}:
                            raise AppError("服务器忽略 identity 编码；不处理压缩下载",502)
                        chunks=[];total=0
                        while True:
                            deadline.remaining()
                            block=response.read1(min(65536,limit-total+1))
                            deadline.remaining()
                            if not block:break
                            total+=len(block)
                            if total>limit:raise AppError(f"资料超过 {limit} 字节下载限制",413,'response_too_large')
                            chunks.append(block)
                        clean=urlunsplit((u.scheme,u.netloc,u.path,u.query,""))
                        return clean,ct,b"".join(chunks)
                finally:conn.close()
        except (OSError,http.client.HTTPException) as exc:
            try:deadline.remaining()
            except TimeoutError:
                raise AppError('资料抓取达到时间上限',504,'timeout') from exc
            if isinstance(exc,TimeoutError):raise AppError('资料抓取达到时间上限',504,'timeout') from exc
            raise AppError(f"资料抓取失败: {exc}",502,"fetch_network") from exc
        raise AppError("资料重定向次数超过上限",502)
