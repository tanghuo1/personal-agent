"""联网工具：网页搜索（Tavily / Brave）与 URL 抓取（HTML / 纯文本 / PDF）。

两个入口都遵守工具层统一契约 ``func(params: dict) -> dict``，
返回 ``{"ok", "data", "message"}``；任何失败（未配置 key、提供商未知、
网络异常、HTTP 非 200、非法 scheme、二进制内容……）都转成可读中文说明，
不会向内核抛未捕获异常，也不会返回栈信息。

提供商配置（全部走环境变量 / ``.env``，均可选）：

- ``SEARCH_PROVIDER``：``tavily``（默认）或 ``brave``；
- ``SEARCH_API_KEY``：搜索服务密钥；留空时按提供商回退到
  ``TAVILY_API_KEY`` / ``BRAVE_API_KEY``。

代理语义：默认直连并禁用环境代理；配置 ``OUTBOUND_PROXY`` 后显式走该代理
（``trust_env`` 仍为 False）。``fetch_url`` 使用共享出站策略，禁用自动重定向
与环境代理，逐跳校验目标并固定已校验 IP，拒绝本机/内网/链路本地/保留地址；
走代理时 SSRF 校验照做。

可选依赖：PDF 文本提取使用 ``pypdf``，未安装时 ``fetch_url`` 返回
“未安装 pypdf” 的可读提示，不写入 ``requirements.txt``。
"""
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


# ---------------------------------------------------------------------------
# 搜索提供商
# ---------------------------------------------------------------------------
def _search_config() -> tuple[str, str]:
    """解析搜索提供商与密钥：提供商缺省 tavily，密钥可回退到提供商专属变量。"""
    provider = (_env("SEARCH_PROVIDER") or "tavily").lower()
    key = resolve_secret(_env("SEARCH_API_KEY"))
    if not key and provider in SUPPORTED_PROVIDERS:
        key = resolve_secret(_env(f"{provider.upper()}_API_KEY"))
    return provider, key


def _normalize_time_range(raw: str) -> str | None:
    """把 time_range 归一化为 day/week/month/year；无法识别返回 None。"""
    return _TIME_RANGE_ALIASES.get(_collapse(raw).lower())


def _normalized_result(
    title: Any, url: Any, snippet: Any, published: Any = None
) -> dict[str, str] | None:
    """归一化单条搜索结果；缺少可用链接时返回 None。"""
    if not isinstance(url, str) or not url.strip():
        return None
    clean_url = url.strip()
    clean_title = _strip_markup(title) if isinstance(title, str) else ""
    clean_snippet = _strip_markup(snippet)
    if len(clean_snippet) > _SNIPPET_LIMIT:
        clean_snippet = clean_snippet[:_SNIPPET_LIMIT] + "…"
    item = {
        "title": clean_title or clean_url,
        "url": clean_url,
        "snippet": clean_snippet,
    }
    if isinstance(published, str) and published.strip():
        item["published"] = _collapse(published)
    return item


def _tavily_search(query: str, key: str, time_range: str | None) -> list[dict[str, str]]:
    """POST Tavily /search 并归一化结果。失败抛 _ToolError。"""
    payload: dict[str, Any] = {
        "api_key": key,
        "query": query,
        "max_results": MAX_RESULTS,
        "search_depth": "basic",
        "include_answer": False,
    }
    if time_range:
        payload["time_range"] = time_range
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

    try:
        with httpx.Client(**_client_options(TAVILY_ENDPOINT, SEARCH_TIMEOUT)) as client:
            response = client.post(TAVILY_ENDPOINT, json=payload, headers=headers)
    except httpx.TimeoutException:
        raise _ToolError(f"Tavily 搜索超时（>{SEARCH_TIMEOUT:g} 秒），请稍后重试") from None
    except httpx.HTTPError as exc:
        raise _ToolError(f"Tavily 搜索网络请求失败：{exc.__class__.__name__}: {exc}") from None

    if response.status_code != 200:
        raise _ToolError(
            f"Tavily 搜索返回异常状态码 HTTP {response.status_code}"
            f"（请检查 SEARCH_API_KEY 是否有效或配额是否用尽）"
        )
    try:
        data = response.json()
    except ValueError:
        raise _ToolError("Tavily 返回内容不是合法 JSON") from None
    items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise _ToolError("Tavily 返回结构异常：缺少 results 列表")

    results: list[dict[str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        item = _normalized_result(
            entry.get("title"),
            entry.get("url"),
            entry.get("content"),
            entry.get("published_date"),
        )
        if item is not None:
            results.append(item)
        if len(results) >= MAX_RESULTS:
            break
    return results


def _brave_search(query: str, key: str, time_range: str | None) -> list[dict[str, str]]:
    """GET Brave web/search 并归一化结果。失败抛 _ToolError。"""
    params: dict[str, Any] = {"q": query, "count": MAX_RESULTS, "text_decorations": False}
    if time_range:
        params["freshness"] = _BRAVE_FRESHNESS[time_range]
    headers = {"X-Subscription-Token": key, "Accept": "application/json"}

    try:
        with httpx.Client(**_client_options(BRAVE_ENDPOINT, SEARCH_TIMEOUT)) as client:
            response = client.get(BRAVE_ENDPOINT, params=params, headers=headers)
    except httpx.TimeoutException:
        raise _ToolError(f"Brave 搜索超时（>{SEARCH_TIMEOUT:g} 秒），请稍后重试") from None
    except httpx.HTTPError as exc:
        raise _ToolError(f"Brave 搜索网络请求失败：{exc.__class__.__name__}: {exc}") from None

    if response.status_code != 200:
        raise _ToolError(
            f"Brave 搜索返回异常状态码 HTTP {response.status_code}"
            f"（请检查 SEARCH_API_KEY 是否有效或配额是否用尽）"
        )
    try:
        data = response.json()
    except ValueError:
        raise _ToolError("Brave 返回内容不是合法 JSON") from None
    web = data.get("web") if isinstance(data, dict) else None
    items = web.get("results") if isinstance(web, dict) else None
    if not isinstance(items, list):
        raise _ToolError("Brave 返回结构异常：缺少 web.results 列表")

    results: list[dict[str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        item = _normalized_result(
            entry.get("title"),
            entry.get("url"),
            entry.get("description"),
            entry.get("page_age") or entry.get("age"),
        )
        if item is not None:
            results.append(item)
        if len(results) >= MAX_RESULTS:
            break
    return results


def web_search(params: dict) -> dict:
    """按配置的提供商做网页搜索，返回归一化结果列表（最多 5 条）。

    参数：params = {"query": str, "time_range"?: "day"|"week"|"month"|"year"}，
          time_range 可省略（也接受 d/w/m/y 简写）。
    返回：成功时 {"ok": True, "data": {"provider", "query",
          "results": [{"title", "url", "snippet", "published"?}]}, "message"}；
          未配置 key、提供商未知、参数非法、网络失败或非 200 时返回
          {"ok": False, "data": {}, "message": <可读中文>}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    query = checked.get("query")
    if not isinstance(query, str) or not query.strip():
        return fail("query 必须是非空字符串")
    query = _collapse(query)

    raw_range = checked.get("time_range")
    time_range: str | None = None
    if raw_range is not None:
        if not isinstance(raw_range, str):
            return fail("time_range 必须是字符串，例如 day、week、month、year")
        time_range = _normalize_time_range(raw_range)
        if time_range is None:
            return fail(
                f"time_range 取值不合法：{raw_range!r}；可选 day、week、month、year"
            )

    provider, key = _search_config()
    if provider not in SUPPORTED_PROVIDERS:
        return fail(
            f"未知搜索提供商：{provider!r}；SEARCH_PROVIDER 仅支持 "
            + "、".join(SUPPORTED_PROVIDERS)
        )
    if not key:
        return fail(
            "未配置搜索 API Key：请设置环境变量 SEARCH_API_KEY"
            f"（当前提供商 {provider}），或 {provider.upper()}_API_KEY"
        )

    try:
        if provider == "tavily":
            results = _tavily_search(query, key, time_range)
        else:
            results = _brave_search(query, key, time_range)
    except _ToolError as exc:
        return fail(str(exc))
    except Exception as exc:  # 兜底：任何意外都不向内核抛栈
        return fail(f"{provider} 搜索失败：{exc.__class__.__name__}: {exc}")

    return ok(
        {"provider": provider, "query": query, "results": results},
        f"已通过 {provider} 搜索到 {len(results)} 条结果",
    )


# ---------------------------------------------------------------------------
# 正文抽取
# ---------------------------------------------------------------------------
class _TextExtractor(HTMLParser):
    """抽取 <title> 与正文纯文本，跳过 script/style/nav/footer 等块。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._title_parts: list[str] = []
        self._parts: list[str] = []
        self._skip_stack: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in _SKIP_TAGS:
            self._skip_stack.append(name)
            return
        if self._skip_stack:
            return
        if name == "title":
            self._in_title = True
            return
        if name in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in _SKIP_TAGS or self._skip_stack:
            return
        if name in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._skip_stack:
            # 从栈顶向下找到同名标签，容忍嵌套与未闭合标签。
            for index in range(len(self._skip_stack) - 1, -1, -1):
                if self._skip_stack[index] == name:
                    del self._skip_stack[index:]
                    break
            return
        if self._skip_stack:
            return
        if name == "title":
            self._in_title = False
            return
        if name in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._parts.append(data)

    def title(self) -> str:
        """返回折叠空白后的标题文本。"""
        return _collapse("".join(self._title_parts))

    def text(self) -> str:
        """返回按段落换行、空白折叠后的正文文本。"""
        lines: list[str] = []
        for line in "".join(self._parts).splitlines():
            collapsed = _collapse(line)
            if collapsed:
                lines.append(collapsed)
        return "\n".join(lines)


def _extract_html(content: bytes, charset: str | None) -> tuple[str, str]:
    """解码并解析 HTML，返回 (title, 正文文本)。"""
    decoded = _decode(content, charset)
    parser = _TextExtractor()
    try:
        parser.feed(decoded)
        parser.close()
    except Exception:  # 解析器对畸形 HTML 已尽量容忍，剩余异常降级为纯文本
        return "", _collapse(_strip_markup(decoded))
    return parser.title(), parser.text()


def _decode(content: bytes, charset: str | None) -> str:
    """按声明编码解码；未声明时依次尝试 utf-8 / gb18030 / latin-1。"""
    candidates = [charset] if charset else []
    candidates.extend(["utf-8", "gb18030"])
    for encoding in candidates:
        if not encoding:
            continue
        try:
            return content.decode(encoding, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    return content.decode("latin-1", errors="replace")


def _pdf_text(content: bytes) -> tuple[str, str, int]:
    """用可选依赖 pypdf 提取 PDF 文本，返回 (title, 文本, 页数)。

    参数：content 为 PDF 原始字节。
    返回：(标题, 正文文本, 解析页数)。
    异常：_ToolError（未安装 pypdf 或解析失败）。
    """
    # 动态导入：pypdf 是可选依赖，不进 requirements.txt，也不参与静态依赖核对。
    try:
        PdfReader = importlib.import_module(_OPTIONAL_PDF_MODULE).PdfReader
    except ImportError:
        raise _ToolError(
            f"未安装 pypdf，无法提取 PDF 文本（可选依赖；{_OPTIONAL_PDF_HINT}）"
        ) from None

    try:
        reader = PdfReader(io.BytesIO(content))
        title = ""
        metadata = getattr(reader, "metadata", None)
        if metadata is not None:
            raw_title = getattr(metadata, "title", "") or ""
            if isinstance(raw_title, str):
                title = _collapse(raw_title)
        pages = list(reader.pages)
        chunks: list[str] = []
        for page in pages[:_PDF_PAGE_LIMIT]:
            try:
                text = page.extract_text() or ""
            except Exception:
                continue
            for line in text.splitlines():
                collapsed = _collapse(line)
                if collapsed:
                    chunks.append(collapsed)
        return title, "\n".join(chunks), min(len(pages), _PDF_PAGE_LIMIT)
    except _ToolError:
        raise
    except Exception as exc:
        raise _ToolError(f"PDF 解析失败：{exc.__class__.__name__}: {exc}") from None


def _content_kind(media_type: str, content: bytes) -> str:
    """判定响应内容类型：pdf / html / text / binary。"""
    media = (media_type or "").lower()
    if content[:5] == b"%PDF-":
        return "pdf"
    if media == "application/pdf":
        return "pdf"
    if media in ("text/html", "application/xhtml+xml"):
        return "html"
    if media.startswith("text/") or media in _TEXT_MEDIA_TYPES:
        return "text"
    if media.endswith("+json") or media.endswith("+xml"):
        return "text"
    if not media or media == "application/octet-stream":
        # 服务端未声明类型：按内容嗅探，含 NUL 字节视为二进制。
        snippet = content[:4096].lower()
        if b"<html" in snippet or b"<!doctype html" in snippet:
            return "html"
        return "binary" if b"\x00" in content[:4096] else "text"
    return "binary"


def _charset_of(content_type: str) -> str | None:
    """从 Content-Type 头里取 charset。"""
    match = re.search(r"charset=([\w\-]+)", content_type or "", re.IGNORECASE)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# URL 抓取
# ---------------------------------------------------------------------------
def fetch_url(params: dict) -> dict:
    """抓取 http/https 页面，抽取标题与正文文本并截断。

    参数：params = {"url": str, "max_chars"?: int}；max_chars 默认 8000，
          超出 [200, 200000] 的部分按边界收敛。
    返回：成功时 {"ok": True, "data": {"url", "final_url", "title", "content",
          "chars", "truncated", "max_chars", "content_type", "pages"?},
          "message"}；非 http/https、HTTP 非 2xx、二进制内容、PDF 缺 pypdf、
          网络失败时返回 {"ok": False, "data": {}, "message": <可读中文>}。
          SSRF 拦截时 data 带 error_code（blocked_private_target /
          redirect_blocked）与 side_effect_state="none"；重定向最多跟随
          ``MAX_REDIRECTS`` 跳，逐跳校验目标并固定 IP。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    raw_url = checked.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return fail("url 必须是非空字符串")
    url = raw_url.strip()

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        return fail(f"URL 解析失败：{exc}")
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        shown = scheme or "无协议"
        return fail(f"仅支持 http/https 链接，已拒绝 {shown} 协议：{url}")
    if not parsed.hostname:
        return fail(f"URL 缺少主机名：{url}")

    raw_max = checked.get("max_chars")
    max_chars = DEFAULT_MAX_CHARS
    if raw_max is not None:
        if not isinstance(raw_max, int) or isinstance(raw_max, bool):
            return fail("max_chars 必须是整数")
        if raw_max <= 0:
            return fail("max_chars 必须大于 0")
        max_chars = max(MIN_MAX_CHARS, min(raw_max, MAX_MAX_CHARS))

    redirects = 0
    current_url = url
    previous_scheme: str | None = None
    final_url = url
    response: httpx.Response | None = None
    try:
        client_options = _client_options(
            url,
            FETCH_TIMEOUT,
            follow_redirects=False,
            strict_transport=True,
        )
        if "proxy" in client_options:
            # 显式代理：由 httpx 按 proxy= 建传输层（trust_env 仍为 False）。
            client_kwargs = client_options
        else:
            client_kwargs = {"transport": _make_transport(), **client_options}
        with httpx.Client(**client_kwargs) as client:
            while True:
                # 每一跳（含首跳）都先校验目标，拒绝本机/内网/保留地址。
                target = _resolve_target(current_url, previous_scheme=previous_scheme)
                final_url = current_url
                response = client.get(
                    outbound_policy.pinned_url(target),
                    headers={"Host": outbound_policy.host_header(target)},
                    extensions={"sni_hostname": target.host},
                    follow_redirects=False,
                )
                if response.status_code in outbound_policy.REDIRECT_STATUSES:
                    # 手动跟随：每一跳都回到循环顶部重新校验，绝不交给 httpx。
                    location = (response.headers.get("location") or "").strip()
                    next_url, redirects = outbound_policy.next_redirect_url(
                        current_url,
                        location,
                        redirects=redirects,
                        status_code=response.status_code,
                    )
                    previous_scheme = target.scheme
                    current_url = next_url
                    final_url = next_url
                    response.close()
                    continue
                break
    except outbound_policy.OutboundPolicyError as exc:
        return fail(
            exc.message,
            {
                "url": url,
                "final_url": final_url,
                "error_code": exc.error_code,
                "side_effect_state": "none",
                "truncated": False,
                **exc.extra,
            },
        )
    except httpx.TimeoutException:
        return fail(f"抓取超时（>{FETCH_TIMEOUT:g} 秒）：{url}")
    except httpx.HTTPError as exc:
        return fail(f"抓取失败：网络请求异常 {exc.__class__.__name__}: {exc}")
    except Exception as exc:  # 兜底：任何意外都不向内核抛栈
        return fail(f"抓取失败：{exc.__class__.__name__}: {exc}")

    assert response is not None

    if response.status_code >= 400:
        reason = (response.reason_phrase or "").strip()
        status = f"HTTP {response.status_code}" + (f" {reason}" if reason else "")
        return fail(f"抓取失败：{status}（{url}）")
    if response.status_code < 200 or response.status_code >= 300:
        return fail(f"抓取失败：非 2xx 状态码 HTTP {response.status_code}（{url}）")

    content_type = response.headers.get("content-type", "")
    media_type = (content_type.split(";")[0] or "").strip().lower()
    content = response.content or b""
    kind = _content_kind(media_type, content)

    data: dict[str, Any] = {
        "url": url,
        "final_url": final_url,
        "content_type": media_type or "未知",
        "max_chars": max_chars,
        "truncated": False,
    }

    if kind == "pdf":
        try:
            title, text, pages = _pdf_text(content)
        except _ToolError as exc:
            return fail(str(exc))
        data["pages"] = pages
        data["title"] = title
    elif kind in ("html", "text"):
        if kind == "html":
            title, text = _extract_html(content, _charset_of(content_type))
        else:
            title, text = "", _collapse(_decode(content, _charset_of(content_type)))
        data["title"] = title
    else:
        return fail(
            "抓取失败：不支持的内容类型 "
            f"{media_type or '未知'}（仅支持 HTML、纯文本、JSON/XML 与 PDF）"
        )

    total = len(text)
    truncated = total > max_chars
    shown = text[:max_chars]
    if truncated:
        shown += (
            f"\n\n[内容已截断：仅显示前 {max_chars} 个字符，总计 {total} 个字符]"
        )

    data.update(
        {
            "content": shown,
            "chars": total,
            "truncated": truncated,
        }
    )
    label = data.get("title") or "无标题"
    message = f"已抓取 {parsed.hostname}：{label}，正文 {total} 字符"
    if truncated:
        message += f"（已截断至 {max_chars} 字符）"
    return ok(data, message)


__all__ = ["web_search", "fetch_url", "MAX_RESULTS", "DEFAULT_MAX_CHARS"]