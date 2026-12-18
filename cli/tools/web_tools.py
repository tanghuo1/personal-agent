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


from . import _web_common, _web_search
from ._reexport import split_facade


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


split_facade(globals(), _web_common, _web_search)
