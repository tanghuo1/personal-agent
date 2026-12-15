"""共享的出站 HTTP 目标校验（SSRF 防护）。

``download_url`` 与 ``fetch_url`` 共用本模块，保证两个入口对
http/https 目标执行同一套严格策略：

- 只接受 http/https；拒绝内嵌用户名/密码；
- 拒绝 localhost / ``*.localhost``；
- 解析主机的全部 IP，拒绝回环、私网、链路本地、组播、未指定、保留、
  站点本地以及非公网的 IPv4-mapped IPv6 地址；其余地址必须 ``is_global``；
- 每一跳重定向都重新校验目标，重定向次数上限 5，拒绝 HTTPS→HTTP 降级；
- 请求连接固定到已校验的 IP，并保留原始 Host 与 SNI，避免校验后再次
  DNS 解析造成重绑定。

出站传输默认 **direct-only**：环境代理（``HTTP_PROXY`` /
``HTTPS_PROXY`` / ``ALL_PROXY`` / ``NO_PROXY``，大小写均不生效）不会参与
``fetch_url`` / ``download_url`` 的连接。只有显式配置 ``OUTBOUND_PROXY``
时才走该代理（``trust_env`` 仍为 False）；SSRF 校验在走代理时同样逐跳执行。
本模块只负责把这一事实暴露给诊断；测试通过替换 ``resolver`` / transport
注入本地夹具，生产策略始终保持严格。
"""
from __future__ import annotations

import ipaddress
import os
import socket
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx  # pyright: ignore[reportMissingImports]

DEFAULT_PORTS = {"http": 80, "https": 443}
# 手动跟随重定向的上限：超过即拒绝，避免重定向环/长链。
MAX_REDIRECTS = 5
# 需要逐跳跟随的 3xx；其它 3xx 按 HTTP 错误处理。
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
USER_AGENT = (
    "Mozilla/5.0 (compatible; personal-agent/1.0; "
    "+https://github.com/tanghuo1/personal-agent)"
)

#: 联网工具的默认出站模式：直连已校验 IP，不读取环境代理。
OUTBOUND_MODE = "direct-only"
#: 显式配置 OUTBOUND_PROXY 后的出站模式。
OUTBOUND_MODE_PROXY = "proxy"

#: 可能让 httpx 走代理的环境变量；检测时大小写不敏感。
PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")

#: 检测到代理环境变量时的统一提示（诊断与文档共用）。
PROXY_GUIDANCE = (
    "tool fetch/download do not use environment proxy; "
    "configure direct access or accept direct-only"
)

Resolver = Callable[[str, int], tuple[str, ...]]


class OutboundPolicyError(Exception):
    """出站策略拒绝：携带机器可读错误码与结构化字段。"""

    def __init__(self, message: str, error_code: str, **extra: object) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.extra = dict(extra)


@dataclass(frozen=True)
class Target:
    """一次请求经过校验的目标：保留原始 URL，连接固定到已校验的 ``ip``。"""

    url: str
    scheme: str
    host: str
    port: int
    ip: str


def hostname_rejected(host: str) -> bool:
    """拒绝 localhost 及其子域（大小写与末尾点号不敏感）。"""
    lowered = (host or "").strip().lower().rstrip(".")
    return lowered == "localhost" or lowered.endswith(".localhost")


def is_public_ip(raw_ip: str) -> bool:
    """判断解析结果是否为可安全访问的公网地址。

    显式排除回环、私网、链路本地、组播、未指定、保留与站点本地地址；
    IPv4-mapped IPv6 按其内嵌的 IPv4 地址重新判定，避免
    ``::ffff:127.0.0.1`` 之类绕过；其余地址一律要求 ``is_global``。
    """
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
        or getattr(addr, "is_site_local", False)
    ):
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return is_public_ip(str(mapped))
    return bool(addr.is_global)


def resolve_host(host: str, port: int) -> tuple[str, ...]:
    """解析主机的全部 IP（去掉 IPv6 scope id 并去重）。

    测试通过替换该函数注入 hosts 映射；生产默认使用系统解析。
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise OutboundPolicyError(
            f"无法解析主机名 {host!r}：{exc}", "network_error", host=host
        ) from None
    ips: list[str] = []
    for info in infos:
        ip = str(info[4][0]).split("%", 1)[0]
        if ip not in ips:
            ips.append(ip)
    return tuple(ips)


def validate_target(
    url: str,
    *,
    previous_scheme: str | None = None,
    resolver: Resolver | None = None,
) -> Target:
    """在每次请求（含每一跳重定向）前校验目标并固定一个已检查的 IP。

    任何非公网解析结果都会抛 ``blocked_private_target``；跳转相关的违规
    （协议、降级、内嵌凭据）统一抛 ``redirect_blocked``。
    """
    redirecting = previous_scheme is not None
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError as exc:
        raise OutboundPolicyError(
            f"URL 解析失败：{exc}",
            "redirect_blocked" if redirecting else "invalid_url",
        ) from None

    if scheme not in ("http", "https"):
        raise OutboundPolicyError(
            f"仅支持 http/https 链接，已拒绝 {scheme or '无协议'} 协议：{url}",
            "redirect_blocked" if redirecting else "invalid_scheme",
            target_url=url,
        )
    if previous_scheme == "https" and scheme == "http":
        raise OutboundPolicyError(
            f"拒绝从 HTTPS 降级到 HTTP 的跳转：{url}",
            "redirect_blocked",
            reason="https_downgrade",
            target_url=url,
        )
    if parsed.username is not None or parsed.password is not None:
        raise OutboundPolicyError(
            "URL 不允许内嵌用户名/密码，拒绝访问",
            "redirect_blocked" if redirecting else "invalid_url",
            reason="embedded_credentials",
            target_url=url,
        )
    if not host:
        raise OutboundPolicyError(
            f"URL 缺少主机名：{url}",
            "redirect_blocked" if redirecting else "invalid_url",
            target_url=url,
        )
    if hostname_rejected(host):
        raise OutboundPolicyError(
            f"拒绝访问本机主机名 {host!r}（可能是回环/内网地址）",
            "blocked_private_target",
            host=host,
            target_url=url,
        )

    port = port or DEFAULT_PORTS[scheme]
    literal = ""
    try:
        literal = str(ipaddress.ip_address(host.split("%", 1)[0]))
    except ValueError:
        resolve = resolver or resolve_host
        ips = resolve(host, port)
    else:
        ips = (literal,)

    if not ips:
        raise OutboundPolicyError(
            f"主机名 {host!r} 未解析到任何地址，拒绝访问",
            "network_error",
            host=host,
            target_url=url,
        )
    for ip in ips:
        if not is_public_ip(ip):
            where = host if literal else f"{host} 解析到 {ip}"
            raise OutboundPolicyError(
                f"拒绝访问非公网地址：{where}",
                "blocked_private_target",
                host=host,
                resolved_ip=ip,
                target_url=url,
            )
    return Target(url=url, scheme=scheme, host=host, port=port, ip=ips[0])


def next_redirect_url(
    current_url: str,
    location: str,
    *,
    redirects: int,
    status_code: int | None = None,
) -> tuple[str, int]:
    """校验一跳重定向的 Location，返回 (下一跳 URL, 已跟随次数)。

    只做结构性校验（Location 存在、次数上限、URL 可拼接）；下一跳的协议、
    凭据、降级与 IP 校验由调用方回到 ``validate_target`` 完成。
    """
    if not location:
        raise OutboundPolicyError(
            f"跳转响应缺少 Location 头（{current_url}）",
            "redirect_blocked",
            reason="missing_location",
            status_code=status_code,
            target_url=current_url,
        )
    if redirects >= MAX_REDIRECTS:
        raise OutboundPolicyError(
            f"重定向次数超过上限 {MAX_REDIRECTS}，已拒绝访问",
            "redirect_blocked",
            reason="too_many_redirects",
            redirects=MAX_REDIRECTS,
            status_code=status_code,
            target_url=current_url,
        )
    try:
        next_url = urljoin(current_url, location)
    except ValueError as exc:
        raise OutboundPolicyError(
            f"跳转 Location 无法解析：{exc}",
            "redirect_blocked",
            reason="invalid_location",
            status_code=status_code,
            target_url=current_url,
        ) from None
    return next_url, redirects + 1


def pinned_url(target: Target) -> str:
    """把请求 URL 的主机替换为已校验 IP，避免连接时再次做 DNS 解析。"""
    return str(httpx.URL(target.url).copy_with(host=target.ip))


def host_header(target: Target) -> str:
    """保留原始 Host（含非默认端口），维持虚拟主机与证书语义。"""
    host = f"[{target.host}]" if ":" in target.host else target.host
    if target.port == DEFAULT_PORTS[target.scheme]:
        return host
    return f"{host}:{target.port}"


def proxy_environment() -> dict[str, bool]:
    """检测代理相关环境变量是否设置（大小写不敏感）。

    只返回变量名与是否非空，绝不返回变量值；代理 URL、用户名和密码不会
    进入诊断报告。空字符串视为未配置。
    """
    configured = {name: False for name in PROXY_ENV_VARS}
    for key, value in os.environ.items():
        name = key.upper()
        if name in configured and (value or "").strip():
            configured[name] = True
    return configured


def mask_proxy_url(proxy: str) -> str:
    """把代理地址中的密码打码，形如 ``http://user:***@host:port``。

    诊断与日志只能展示返回值，避免凭据泄漏。没有用户信息的地址原样返回；
    解析失败且含 ``@`` 时整体打码。
    """
    raw = (proxy or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "***" if "@" in raw else raw
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, hostport = netloc.rpartition("@")
        username = userinfo.split(":", 1)[0]
        netloc = f"{username}:***@{hostport}" if username else f"***@{hostport}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def make_transport(proxy: str | None = None) -> httpx.BaseTransport:
    """生产传输层：默认直连，禁用环境代理与 netrc（策略为 direct-only）。

    传入显式 ``proxy`` 时走该代理，但仍禁用环境代理（``trust_env=False``）。
    """
    if proxy:
        return httpx.HTTPTransport(proxy=proxy, trust_env=False)
    return httpx.HTTPTransport(trust_env=False)


__all__ = [
    "DEFAULT_PORTS",
    "MAX_REDIRECTS",
    "REDIRECT_STATUSES",
    "USER_AGENT",
    "OUTBOUND_MODE",
    "OUTBOUND_MODE_PROXY",
    "PROXY_ENV_VARS",
    "PROXY_GUIDANCE",
    "OutboundPolicyError",
    "Target",
    "hostname_rejected",
    "is_public_ip",
    "resolve_host",
    "validate_target",
    "next_redirect_url",
    "pinned_url",
    "host_header",
    "proxy_environment",
    "mask_proxy_url",
    "make_transport",
]
