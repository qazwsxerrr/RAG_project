"""src/rag_kb/core/network/http_pool.py —— 按事件循环隔离的异步 HTTP 连接池与逐跳 SSRF 校验器。"""

import asyncio
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse
import httpcore
import httpx

from rag_kb.core.network.egress import SSRFSecurityError, resolve_and_validate_public_ips, validate_outbound_url_async

_EXTERNAL_CLIENTS: Dict[int, httpx.AsyncClient] = {}
_INTERNAL_CLIENTS: Dict[int, httpx.AsyncClient] = {}
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_SAFE_META_CHARS_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")
_BODY_KEYS = ("json", "data", "content", "files")


def _clean_meta_token(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value) if isinstance(value, (int, float)) else (value.strip() if isinstance(value, str) else "")
    return raw[:64] if raw and _SAFE_META_CHARS_RE.fullmatch(raw) else None


def format_safe_upstream_meta(source: Any) -> str:
    """仅提取安全短枚举/ID 元信息（code / error.type / error.code / trace_id），严禁拼入响应原文或 error.message"""
    data, headers = (source, None) if isinstance(source, dict) else (None, None)
    if data is None and (isinstance(source, httpx.Response) or hasattr(source, "json")):
        headers = getattr(source, "headers", None)
        try:
            parsed = source.json()
            data = parsed if isinstance(parsed, dict) else None
        except Exception:
            data = None
    parts: List[str] = []
    if data:
        err_obj = data.get("error") if isinstance(data.get("error"), dict) else None
        for key, raw_val in (
            ("code", data.get("code")), ("error.type", err_obj.get("type") if err_obj else None),
            ("error.code", err_obj.get("code") if err_obj else None),
            ("trace_id", data.get("trace_id") or data.get("request_id")),
        ):
            tok = _clean_meta_token(raw_val)
            if tok is not None:
                parts.append(f"{key}={tok}")
    if headers is not None and not any(p.startswith("trace_id=") for p in parts):
        for hdr_name in ("x-trace-id", "x-request-id"):
            tok = _clean_meta_token(headers.get(hdr_name))
            if tok is not None:
                parts.append(f"trace_id={tok}")
                break
    return f" [{', '.join(parts)}]" if parts else ""


class _SSRFSafeNetworkBackend(httpcore.AsyncNetworkBackend):
    """在真实 TCP 建连点绑定已验证公网字面量 IP，消除 DNS Rebinding 窗口并保留 TLS SNI 校验"""

    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(self, host: str, port: int, timeout: Optional[float] = None, local_address: Optional[str] = None, socket_options: Optional[Iterable[Any]] = None) -> httpcore.AsyncNetworkStream:
        last_exc: Optional[Exception] = None
        for ip in await asyncio.to_thread(resolve_and_validate_public_ips, host, port):
            try:
                return await self._inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(self, path: str, timeout: Optional[float] = None, socket_options: Optional[Iterable[Any]] = None) -> httpcore.AsyncNetworkStream:
        raise SSRFSecurityError("禁止外网客户端连接 Unix Socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _current_loop_id() -> int:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return 0


def _origin_tuple(url: str) -> Tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFSecurityError(f"【出网安全拦截】仅支持 HTTP/HTTPS 协议，拒绝访问协议: {scheme}")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise SSRFSecurityError(f"【出网安全拦截】非法 URL 端口: {e}") from e
    return scheme, (parsed.hostname or "").lower(), port


def _strip_redirect_payload(req_kwargs: Dict[str, Any], strip_auth: bool = False) -> None:
    if req_kwargs.get("headers") is not None:
        hdrs = httpx.Headers(req_kwargs["headers"])
        for key in (("authorization", "cookie", "content-length", "content-type") if strip_auth else ("content-length", "content-type")):
            hdrs.pop(key, None)
        req_kwargs["headers"] = hdrs
    if strip_auth:
        req_kwargs.pop("cookies", None)
    for body_key in _BODY_KEYS:
        req_kwargs.pop(body_key, None)


def _get_pooled_client(pool: Dict[int, httpx.AsyncClient], *, external: bool) -> httpx.AsyncClient:
    loop_id = _current_loop_id()
    client = pool.get(loop_id)
    if client is not None and not client.is_closed:
        return client
    if external:
        transport = httpx.AsyncHTTPTransport(trust_env=False, limits=httpx.Limits(max_connections=100, max_keepalive_connections=30, keepalive_expiry=30.0))
        transport._pool._network_backend = _SSRFSafeNetworkBackend(transport._pool._network_backend)
        client = httpx.AsyncClient(follow_redirects=False, trust_env=False, transport=transport, timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0))
    else:
        client = httpx.AsyncClient(follow_redirects=False, trust_env=False, limits=httpx.Limits(max_connections=50, max_keepalive_connections=20, keepalive_expiry=30.0), timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0))
    pool[loop_id] = client
    return client

def get_external_http_client() -> httpx.AsyncClient:
    """获取当前事件循环绑定的共享外网异步 HTTP 连接池（绑定公网 IP，禁用代理与自动重定向）"""
    return _get_pooled_client(_EXTERNAL_CLIENTS, external=True)

def get_internal_http_client() -> httpx.AsyncClient:
    """获取当前事件循环绑定的内网异步 HTTP 连接池（仅用于内部 AUTH_CENTER_BASE_URL）"""
    return _get_pooled_client(_INTERNAL_CLIENTS, external=False)


async def _send_external(
    method: str, url: str, *, max_redirects: int = 3,
    allow_cross_origin_redirects: bool = False, stream: bool = False, **kwargs: Any,
) -> httpx.Response:
    client, current_method, current_url = get_external_http_client(), method.upper(), url
    req_kwargs = dict(kwargs)
    req_kwargs.pop("follow_redirects", None)
    send_kwargs: Dict[str, Any] = {"stream": True, "follow_redirects": False}
    if "auth" in req_kwargs:
        send_kwargs["auth"] = req_kwargs.pop("auth")
    allowed_hops = max(0, int(max_redirects))
    for hop in range(allowed_hops + 1):
        await validate_outbound_url_async(current_url)
        resp = await client.send(client.build_request(current_method, current_url, **req_kwargs), **send_kwargs)
        location = resp.headers.get("location")
        if resp.status_code in _REDIRECT_STATUS_CODES and location:
            await resp.aclose()
            if hop >= allowed_hops:
                p = urlparse(current_url)
                raise httpx.TooManyRedirects(f"外部请求重定向次数超限 (max_redirects={allowed_hops}): {p.scheme}://{p.netloc}{p.path}")
            next_url = urljoin(current_url, location)
            cur_origin, next_origin = _origin_tuple(current_url), _origin_tuple(next_url)
            if cur_origin[0] == "https" and next_origin[0] == "http":
                raise SSRFSecurityError("禁止 HTTPS 降级重定向至 HTTP")
            if cur_origin != next_origin:
                if not allow_cross_origin_redirects or current_method not in ("GET", "HEAD"):
                    raise SSRFSecurityError("禁止敏感请求跨源重定向")
                _strip_redirect_payload(req_kwargs, strip_auth=True)
                send_kwargs.pop("auth", None)
            req_kwargs.pop("params", None)
            if resp.status_code == 303 or (resp.status_code in (301, 302) and current_method == "POST"):
                current_method = "GET"
                _strip_redirect_payload(req_kwargs)
            current_url = next_url
            continue
        if not stream:
            try:
                await resp.aread()
            except BaseException:
                await resp.aclose()
                raise
        return resp
    raise httpx.TooManyRedirects(f"外部请求重定向次数超限 (max_redirects={allowed_hops})")


async def request_external(method: str, url: str, *, max_redirects: int = 3, allow_cross_origin_redirects: bool = False, **kwargs: Any) -> httpx.Response:
    """发起受逐跳异步 SSRF 校验与真实连接 IP 绑定保护的外部 HTTP 请求"""
    return await _send_external(method, url, max_redirects=max_redirects, allow_cross_origin_redirects=allow_cross_origin_redirects, stream=False, **kwargs)

@asynccontextmanager
async def stream_external(method: str, url: str, *, max_redirects: int = 3, allow_cross_origin_redirects: bool = False, **kwargs: Any) -> AsyncIterator[httpx.Response]:
    """发起受逐跳异步 SSRF 校验与真实连接 IP 绑定保护的外部流式 HTTP 请求"""
    resp = await _send_external(method, url, max_redirects=max_redirects, allow_cross_origin_redirects=allow_cross_origin_redirects, stream=True, **kwargs)
    try:
        yield resp
    finally:
        await resp.aclose()

async def close_http_pools() -> None:
    """关闭并移除当前事件循环绑定的外网与内网 HTTP 客户端池"""
    loop_id = _current_loop_id()
    for pool in (_EXTERNAL_CLIENTS, _INTERNAL_CLIENTS):
        client = pool.pop(loop_id, None)
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass
