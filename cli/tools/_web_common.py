"""联网工具共享常量、错误类型与出站/文本辅助（web_tools 拆分）。"""
from __future__ import annotations

import html as _html
import importlib
import io
import os
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import httpx  # pyright: ignore[reportMissingImports]

from agent.secrets import resolve_secret

from . import fail, ok, outbound_policy, validate_params

# 搜索 / 抓取的网络超时（秒）；失败快速返回，不做重试。
SEARCH_TIMEOUT = 12.0
FETCH_TIMEOUT = 15.0

# 搜索结果条数上限。
MAX_RESULTS = 5
# 正文截断默认值与上下限（防止把上下文撑爆）。
DEFAULT_MAX_CHARS = 8000
MIN_MAX_CHARS = 200
MAX_MAX_CHARS = 200_000

# 单条摘要展示上限。
_SNIPPET_LIMIT = 500
# 可选 PDF 解析依赖：故意不写进 requirements.txt，缺失时降级为可读提示。
_OPTIONAL_PDF_MODULE = "pypdf"
_OPTIONAL_PDF_HINT = "安装后可重试：pip install pypdf"
# PDF 最多解析的页数。
_PDF_PAGE_LIMIT = 50

TAVILY_ENDPOINT = "https://api.tavily.com/search"
BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"

SUPPORTED_PROVIDERS = ("tavily", "brave")

# time_range 取值别名 → 标准值（Tavily 的 day/week/month/year）。
_TIME_RANGE_ALIASES = {
    "d": "day",
    "day": "day",
    "1d": "day",
    "w": "week",
    "week": "week",
    "1w": "week",
    "m": "month",
    "month": "month",
    "1m": "month",
    "y": "year",
    "year": "year",
    "1y": "year",
}
# Brave 的 freshness 参数映射。
_BRAVE_FRESHNESS = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}

_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})

_USER_AGENT = outbound_policy.USER_AGENT
MAX_REDIRECTS = outbound_policy.MAX_REDIRECTS

# 需要整块丢弃的标签（导航、页脚、脚本、样式等）。
_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "nav",
        "footer",
        "noscript",
        "template",
        "svg",
        "iframe",
        "canvas",
        "form",
    }
)
# 视为段落边界的块级标签。
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
# 纯文本类型判定。
_TEXT_MEDIA_TYPES = frozenset(
    {
        "application/json",
        "application/ld+json",
        "application/xml",
        "application/xhtml+xml",
        "application/rss+xml",
        "application/atom+xml",
        "application/javascript",
    }
)
_TAG_RE = re.compile(r"<[^>]+>")


class _ToolError(Exception):
    """内部可读错误：消息直接作为 ``fail()`` 的说明返回给调用方。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _env(name: str) -> str:
    """读取环境变量并去空白。"""
    return (os.getenv(name) or "").strip()


def _is_local_host(host: str) -> bool:
    """判断主机是否为本机地址（本机地址直连，不走代理）。"""
    lowered = (host or "").lower()
    return lowered in _LOCAL_HOSTNAMES or lowered.endswith(".localhost")


def _outbound_proxy() -> str:
    """读取显式出站代理（``OUTBOUND_PROXY``）；未配置返回空字符串。"""
    try:
        from agent import config as _config

        return _config.get_outbound_proxy()
    except Exception:  # noqa: BLE001 - 配置不可用时按直连处理
        return ""


def _client_options(
    url: str,
    timeout: float,
    *,
    follow_redirects: bool = True,
    strict_transport: bool = False,
) -> dict[str, Any]:
    """按 URL 主机与显式出站代理决定 httpx 客户端参数。

    默认本机地址与严格出站直连并绕过系统代理；配置 ``OUTBOUND_PROXY`` 时
    使用 ``proxy=`` 显式代理，``trust_env`` 仍为 False。``fetch_url`` 传
    ``follow_redirects=False`` 与 ``strict_transport=True``：重定向由工具
    逐跳校验，连接固定到已校验 IP，不交给环境代理重新解析。
    """
    host = urlsplit(url).hostname or ""
    options: dict[str, Any] = {
        "timeout": timeout,
        "headers": {"User-Agent": _USER_AGENT},
        "follow_redirects": follow_redirects,
    }
    proxy = _outbound_proxy()
    if proxy:
        options["proxy"] = proxy
        options["trust_env"] = False
    elif strict_transport or _is_local_host(host):
        # 本机地址/严格出站直连，绕过系统代理。
        options["trust_env"] = False
    return options


def _resolve_host(host: str, port: int) -> tuple[str, ...]:
    """解析主机的全部 IP（测试可替换该函数注入 hosts 映射）。"""
    return outbound_policy.resolve_host(host, port)


def _resolve_target(
    url: str, *, previous_scheme: str | None = None
) -> outbound_policy.Target:
    """校验目标并固定一个已检查的 IP（每一跳都重新校验）。"""
    return outbound_policy.validate_target(
        url, previous_scheme=previous_scheme, resolver=_resolve_host
    )


def _make_transport() -> httpx.BaseTransport:
    """生产传输层：直连，禁用环境代理与 netrc（测试可替换该函数）。"""
    return outbound_policy.make_transport()


def _validated_get_bytes(
    url: str,
    timeout: float,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """经共享出站策略校验的 GET，返回 ``(状态码, 响应体)``。

    客户端参数复用 :func:`_client_options`（``trust_env=False``，配置
    ``OUTBOUND_PROXY`` 时显式 ``proxy=``）。每一跳（含首跳）都先校验目标，
    拒绝本机/内网/保留地址并把连接固定到已校验 IP；重定向逐跳手动跟随，
    最多 ``outbound_policy.MAX_REDIRECTS`` 跳。HTTP 4xx/5xx 抛
    ``httpx.HTTPStatusError``，策略拒绝抛 ``OutboundPolicyError``。
    """
    redirects = 0
    current_url = url
    previous_scheme: str | None = None
    client_options = _client_options(
        url, timeout, follow_redirects=False, strict_transport=True
    )
    if "proxy" in client_options:
        # 显式代理：由 httpx 按 proxy= 建传输层（trust_env 仍为 False）。
        client_kwargs = client_options
    else:
        client_kwargs = {"transport": _make_transport(), **client_options}
    with httpx.Client(**client_kwargs) as client:
        while True:
            target = _resolve_target(current_url, previous_scheme=previous_scheme)
            request_headers = {"Host": outbound_policy.host_header(target)}
            if headers:
                request_headers.update(headers)
            response = client.get(
                outbound_policy.pinned_url(target),
                headers=request_headers,
                extensions={"sni_hostname": target.host},
                follow_redirects=False,
            )
            if response.status_code in outbound_policy.REDIRECT_STATUSES:
                location = (response.headers.get("location") or "").strip()
                next_url, redirects = outbound_policy.next_redirect_url(
                    current_url,
                    location,
                    redirects=redirects,
                    status_code=response.status_code,
                )
                previous_scheme = target.scheme
                current_url = next_url
                response.close()
                continue
            if response.status_code >= 400:
                response.raise_for_status()
            return response.status_code, response.content


def _collapse(text: str) -> str:
    """折叠空白：把连续空白压成单个空格，去掉首尾空白。"""
    return " ".join((text or "").split())


def _strip_markup(text: str) -> str:
    """去掉内联标签并还原实体（搜索摘要常含 <strong> 高亮）。"""
    if not isinstance(text, str):
        return ""
    cleaned = _html.unescape(_TAG_RE.sub(" ", text))
    return _collapse(cleaned)
