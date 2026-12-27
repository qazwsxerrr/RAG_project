"""src/rag_kb/core/network/egress.py —— 统一出网安全网关与 SSRF 防御器。

遵循 SECURITY_MODEL.md 规范 (方向二：工具调用与 SSRF / 文件安全)：
1. 仅放行 HTTP/HTTPS 协议，可选域名白名单校验；
2. 严禁访问私网/回环/链路本地/组播/保留/未指定 IP (含 IPv4 映射 IPv6)；
3. DNS resolve 后二次核验全部目标 IP，防御 DNS Rebinding 与 SSRF；
4. 提供异步封装 validate_outbound_url_async，避免阻塞事件循环。
"""

import asyncio
import ipaddress
import socket
from typing import List, Optional, Set
from urllib.parse import urlparse


class SSRFSecurityError(RuntimeError):
    """SSRF 安全拦截异常 (Fail-Fast)"""


DEFAULT_ALLOWED_DOMAINS: Set[str] = {
    "myqcloud.com",
    "aliyuncs.com",
    "aliyun.com",
    "mineru.net",
    "siliconflow.cn",
    "siliconflow.com",
    "openai.com",
    "x.ai",
    "deepseek.com",
    "bigmodel.cn",
    "volces.com",
    "volcengine.com",
    "weixin.qq.com",
    "dingtalk.com",
    "feishu.cn",
    "larksuite.com",
    "openxlab.org.cn",
    "shlab.tech",
}


def is_private_or_restricted_ip(ip_str: str) -> bool:
    """核验 IP 是否属于私网、回环、链路本地、组播、保留或未指定地址"""
    try:
        ip = ipaddress.ip_address(ip_str)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or not ip.is_global
        )
    except ValueError:
        return True


def resolve_and_validate_public_ips(hostname: str, port: int) -> List[str]:
    """解析目标主机名并对全部解析结果执行受限 IP 核验（Fail-Fast），返回去重后的公网字面量 IP 列表"""
    hostname_clean = (hostname or "").strip().lower()
    if hostname_clean.startswith("[") and hostname_clean.endswith("]"):
        hostname_clean = hostname_clean[1:-1]
    if not hostname_clean:
        raise SSRFSecurityError("【出网安全拦截】目标主机名为空")

    try:
        ip_obj = ipaddress.ip_address(hostname_clean)
        is_direct_ip = True
    except ValueError:
        ip_obj = None
        is_direct_ip = False

    if is_direct_ip:
        if is_private_or_restricted_ip(hostname_clean):
            raise SSRFSecurityError(f"【SSRF 拦截】严禁直接请求私有/内网 IP 地址: {hostname_clean}")
        return [str(ip_obj)]

    try:
        addr_info = socket.getaddrinfo(hostname_clean, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise SSRFSecurityError(f"【出网安全拦截】目标主机 DNS 解析失败: {hostname_clean} ({e})") from e

    resolved_ips: List[str] = []
    for item in addr_info:
        ip_str = str(item[4][0])
        if is_private_or_restricted_ip(ip_str):
            raise SSRFSecurityError(
                f"【SSRF 拦截】域名 {hostname_clean} 解析为内部私有 IP ({ip_str})，触发安全熔断！"
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise SSRFSecurityError(f"【出网安全拦截】域名 {hostname_clean} 未解析出任何有效公网 IP")

    return resolved_ips


def validate_outbound_url(
    url: str,
    allowed_domains: Optional[Set[str]] = None,
    allow_custom_domains: bool = True,
) -> None:
    """出网 URL 综合 SSRF 安全校验（阻断非 http/https、受限 IP 及全部 DNS 解析记录）"""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFSecurityError(f"【出网安全拦截】仅支持 HTTP/HTTPS 协议，拒绝访问协议: {scheme}")

    hostname = parsed.hostname
    if not hostname:
        raise SSRFSecurityError("【出网安全拦截】无法解析 URL 中的目标主机名")

    hostname_clean = hostname.lower().strip()
    if not allow_custom_domains:
        whitelist = allowed_domains or DEFAULT_ALLOWED_DOMAINS
        is_whitelisted = any(
            hostname_clean == d or hostname_clean.endswith(f".{d}")
            for d in whitelist
        )
        if not is_whitelisted:
            raise SSRFSecurityError(f"【出网安全拦截】目标域名不在受信任白名单内: {hostname_clean}")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise SSRFSecurityError(f"【出网安全拦截】非法 URL 端口: {e}") from e

    resolve_and_validate_public_ips(hostname_clean, port)


async def validate_outbound_url_async(url: str) -> None:
    """异步出网 SSRF 校验（将阻塞 DNS 解析移入线程池，避免卡顿事件循环）"""
    await asyncio.to_thread(validate_outbound_url, url)
