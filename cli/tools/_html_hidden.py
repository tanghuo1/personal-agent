"""A1/A3：单次 HTML 解析同时产出可见文字、链接、隐藏文字与资源地址。

只读模块，不改变 ``_mail_base`` 里 ``_html_to_text`` / ``_extract_html_links``。
A3 起：
- CSS 地址改用 ``_html_css`` 的线性扫描（替代回溯正则），先解码 CSS 转义，
  支持 ``@import'x'`` 与 ``image-set()``；
- ``<script>`` 内容计入隐藏文字；
- meta refresh 不写 ``url=`` 时取分号后的部分；
- 整段 HTML 先截到 512 KB 再分析，并加总耗时与回调预算上限；超时、超长、
  srcdoc / 条件注释嵌套超过 3 层时都置 ``incomplete``（预览给
  ``htmlAnalysisIncomplete: true``，绝不判「一致」）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from ._html_css import scan_css_content_texts, scan_css_urls
from ._mail_consistency import check_tag_whitelist

MAX_RECURSION_DEPTH = 3
HTML_ANALYSIS_MAX_CHARS = 512 * 1024
HTML_ANALYSIS_BUDGET_S = 1.0
# 回调次数上限：512 KB 内密集 ``<p>a</p>`` 也只有约 13.1 万次回调，而 ``"<" * 500000``
# 这类无标签输入会产生 50 万次回调；20 万次上限既不影响密集正常邮件又能确定性兜底。
HTML_ANALYSIS_MAX_CALLBACKS = 200_000
# feed 后未闭合标签/注释的残留缓冲上限：过大时 close() 内部会反复扫描缓冲，
# 直接截停并标 incomplete，避免在 close() 里卡死。
_MAX_PENDING_RAWDATA = 16 * 1024
_FEED_CHUNK_CHARS = 32 * 1024

# void 元素没有结束标签，不能进标签栈，否则后面的内容会被误判为在它内部。
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "frame",
        "hr",
        "img",
        "input",
        "keygen",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_HIDDEN_TAGS = frozenset({"noscript", "template"})
_HIDDEN_TEXT_ATTRS = ("alt", "title", "aria-label", "placeholder")
_RESOURCE_ATTRS = frozenset(
    {
        "href",
        "src",
        "background",
        "poster",
        "data",
        "action",
        "formaction",
        "xlink:href",
        "ping",
        "codebase",
        "cite",
        "longdesc",
    }
)
# 与 _mail_base._BLOCK_TAGS 一致：可见文字换行口径不变。
_TEXT_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
        "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
        "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
        "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
        "ul",
    }
)

_CONDITIONAL_COMMENT_RE = re.compile(
    r"^\s*\[if\b[^\]]*\]\s*>(.*?)(?:<!\[endif\]|\[endif\])\s*$",
    re.IGNORECASE | re.DOTALL,
)
_CONDITIONAL_DEPTH_RE = re.compile(r"<!--\s*\[if\b", re.IGNORECASE)
_META_REFRESH_URL_RE = re.compile(
    r"url\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^;\s]+))", re.IGNORECASE
)
_WS_INLINE_RE = re.compile(r"[ \t\f\v ]+")


class _HtmlAnalysisTimeout(Exception):
    """内部异常：HTML 分析超出时间/规模预算，立即停止解析。"""


@dataclass
class HtmlAnalysis:
    """整段 HTML 的一次性分析结果。"""

    text: str = ""
    links: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    resources: list[dict[str, str]] = field(default_factory=list)
    hrefs: list[str] = field(default_factory=list)
    incomplete: bool = False
    incomplete_reason: str = ""
    first_bad_tag: str = ""
    first_bad_attr: str = ""
    first_bad_href: str = ""
    has_comment: bool = False


def _first_group(match: re.Match[str]) -> str:
    for group in match.groups():
        if group is not None:
            return group
    return ""


def _split_srcset(value: str) -> list[str]:
    """把 srcset 拆成单个地址：每段取空白前的 URL 部分。"""
    urls: list[str] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        url = part.split()[0]
        if url:
            urls.append(url)
    return urls


_ZERO_UNITS = ("rem", "px", "em", "pt", "pc", "ex", "ch", "vw", "vh", "%")


def _style_is_hidden(style: str) -> bool:
    """线性判断 CSS style 是否把元素隐藏（按 ``;`` 分声明，不用回溯正则）。"""
    if not style:
        return False
    for decl in style.lower().split(";"):
        prop, sep, value = decl.partition(":")
        if not sep:
            continue
        prop = prop.strip()
        value = value.strip()
        if prop == "display" and value == "none":
            return True
        if prop == "visibility" and value == "hidden":
            return True
        if prop not in ("font-size", "opacity"):
            continue
        if value.endswith("!important"):
            value = value[: -len("!important")].strip()
        for unit in _ZERO_UNITS:
            if value.endswith(unit):
                value = value[: -len(unit)].strip()
                break
        try:
            if value and float(value) == 0.0:
                return True
        except ValueError:
            continue
    return False


def _resource_kind(tag: str, attr: str) -> str:
    """把资源属性映射到展示类别：链接 / 图片 / 样式 / 跳转 / 表单 / 其他。"""
    tag = tag.lower()
    attr = attr.lower()
    if attr == "href":
        if tag == "base":
            return "其他"
        if tag == "link":
            return "样式"
        return "链接"
    if attr == "xlink:href":
        return "链接"
    if attr in ("srcset", "background", "poster"):
        return "图片"
    if attr == "src":
        if tag in ("img", "image", "source", "input", "track"):
            return "图片"
        return "其他"
    if attr in ("action", "formaction"):
        return "表单"
    if attr in ("cite", "longdesc"):
        return "链接"
    return "其他"


def _is_relative(url: str) -> bool:
    return not urlparse(url).scheme


def _format_text(chunks: list[str]) -> str:
    """与 ``_HTMLTextExtractor.text()`` 相同的行内/空行归一化。"""
    raw = "".join(chunks)
    lines = [_WS_INLINE_RE.sub(" ", line).strip() for line in raw.splitlines()]
    cleaned: list[str] = []
    for line in lines:
        if not line:
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def _meta_refresh_url(content: str) -> str:
    match = _META_REFRESH_URL_RE.search(content)
    if match:
        return _first_group(match).strip()
    if ";" not in content:
        return ""
    _delay, _sep, rest = content.partition(";")
    candidate = rest.strip()
    if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in ("\"", "'"):
        candidate = candidate[1:-1].strip()
    return candidate


class _HtmlAnalyzer(HTMLParser):
    """一次解析同时收集可见文字、链接、隐藏文字、资源地址与白名单信息。"""

    def __init__(self, depth: int, state: dict) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = depth
        self.state = state  # 顶层共享：deadline / calls / incomplete 标记 / base_href
        self.hidden: list[str] = []
        self.raw_resources: list[dict[str, str]] = []
        self.links: list[str] = []
        self.hrefs: list[str] = []
        self.chunks: list[str] = []
        self.base_href = ""
        self._hidden_seen: set[str] = set()
        self._resource_seen: set[str] = set()
        self._link_seen: set[str] = set()
        self._href_seen: set[str] = set()
        self._stack: list[tuple[str, bool]] = []
        self._style_buf: list[str] | None = None
        self._script_depth = 0
        self._text_skip_depth = 0
        self.first_bad_tag = ""
        self.first_bad_attr = ""
        self.first_bad_href = ""
        self.has_comment = False

    # ---- 预算与状态 ----
    def _tick(self) -> None:
        calls = self.state["calls"] + 1
        self.state["calls"] = calls
        if calls % 500 == 0 and time.monotonic() > self.state["deadline"]:
            raise _HtmlAnalysisTimeout()
        if calls > HTML_ANALYSIS_MAX_CALLBACKS:
            raise _HtmlAnalysisTimeout()

    def _mark_incomplete(self, reason: str) -> None:
        self.state["incomplete"] = True
        if not self.state["incomplete_reason"]:
            self.state["incomplete_reason"] = reason

    # ---- 收集辅助 ----
    def _add_hidden(self, text: str) -> None:
        value = text.strip()
        if not value or value in self._hidden_seen:
            return
        self._hidden_seen.add(value)
        self.hidden.append(value)

    def _add_resource_raw(self, url: str, kind: str) -> None:
        value = url.strip()
        if not value or value in self._resource_seen:
            return
        self._resource_seen.add(value)
        self.raw_resources.append({"url": value, "kind": kind})

    def _collect_css(self, css: str) -> None:
        deadline = self.state["deadline"]
        for url in scan_css_urls(css, deadline=deadline):
            self._add_resource_raw(url, "样式")
        for text in scan_css_content_texts(css, deadline=deadline):
            value = text.strip()
            if value:
                self._add_hidden(value)

    def _merge_child(self, html: str, depth: int) -> None:
        child = _run_parser(html, depth, self.state)
        for item in child.hidden:
            self._add_hidden(item)
        for item in child.raw_resources:
            self._add_resource_raw(item["url"], item["kind"])
        if child.first_bad_tag and not self.first_bad_tag:
            self.first_bad_tag = child.first_bad_tag
        if child.first_bad_attr and not self.first_bad_attr:
            self.first_bad_attr = child.first_bad_attr
        if child.has_comment:
            self.has_comment = True
        if not self.base_href and child.base_href:
            self.base_href = child.base_href

    def _flush_style(self) -> None:
        if self._style_buf is None:
            return
        css = "".join(self._style_buf)
        self._style_buf = None
        self._collect_css(css)

    # ---- HTMLParser 回调 ----
    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self._tick()
        tag = tag.lower()
        attrs_map = {name.lower(): (value or "") for name, value in attrs}
        self._process_attrs(tag, attrs, attrs_map)
        if tag == "script":
            self._script_depth += 1
        if tag == "style":
            self._text_skip_depth += 1
        elif tag in _TEXT_BLOCK_TAGS:
            self.chunks.append("\n")
        if tag in _VOID_TAGS:
            return
        parent_hidden = self._stack[-1][1] if self._stack else False
        own_hidden = tag in _HIDDEN_TAGS or _style_is_hidden(
            attrs_map.get("style", "")
        )
        self._stack.append((tag, parent_hidden or own_hidden))
        if tag == "style" and self._style_buf is None:
            self._style_buf = []

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self._tick()
        tag = tag.lower()
        attrs_map = {name.lower(): (value or "") for name, value in attrs}
        self._process_attrs(tag, attrs, attrs_map)
        if tag in _TEXT_BLOCK_TAGS:
            self.chunks.append("\n")

    def _process_attrs(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        attrs_map: dict[str, str],
    ) -> None:
        for raw_name, raw_value in attrs:
            name = raw_name.lower()
            value = str(raw_value or "").strip()
            if name in ("href", "src") and value and value not in self._link_seen:
                self._link_seen.add(value)
                self.links.append(value)
            if name == "href" and value and value not in self._href_seen:
                self._href_seen.add(value)
                self.hrefs.append(value)
        if not self.first_bad_tag and not self.first_bad_attr and not self.first_bad_href:
            bad_tag, bad_attr, bad_href = check_tag_whitelist(tag, attrs)
            if bad_tag:
                self.first_bad_tag = bad_tag
            elif bad_attr:
                self.first_bad_attr = bad_attr
            elif bad_href:
                self.first_bad_href = bad_href

        for name in _HIDDEN_TEXT_ATTRS:
            value = attrs_map.get(name, "")
            if value.strip():
                self._add_hidden(value)
        if tag in ("input", "textarea"):
            value = attrs_map.get("value", "")
            if value.strip():
                self._add_hidden(value)
        style = attrs_map.get("style", "")
        if style:
            self._collect_css(style)
        for raw_name, raw_value in attrs:
            name = raw_name.lower()
            value = str(raw_value or "").strip()
            if not value:
                continue
            if name == "srcset":
                for url in _split_srcset(value):
                    self._add_resource_raw(url, _resource_kind(tag, "srcset"))
            elif name in _RESOURCE_ATTRS:
                if name == "ping":
                    for url in value.split():
                        self._add_resource_raw(url, _resource_kind(tag, name))
                else:
                    self._add_resource_raw(value, _resource_kind(tag, name))
                if tag == "base" and name == "href" and not self.base_href:
                    self.base_href = value
        if tag == "meta" and attrs_map.get("http-equiv", "").strip().lower() == "refresh":
            url = _meta_refresh_url(attrs_map.get("content", ""))
            if url:
                self._add_resource_raw(url, "跳转")
        srcdoc = attrs_map.get("srcdoc", "")
        if srcdoc.strip():
            if self.depth < MAX_RECURSION_DEPTH:
                self._merge_child(srcdoc, self.depth + 1)
            else:
                self._mark_incomplete(f"srcdoc 嵌套超过 {MAX_RECURSION_DEPTH} 层")

    def handle_endtag(self, tag: str) -> None:
        self._tick()
        tag = tag.lower()
        if tag == "style":
            self._flush_style()
            self._text_skip_depth = max(0, self._text_skip_depth - 1)
        if tag == "script":
            self._script_depth = max(0, self._script_depth - 1)
        elif tag in _TEXT_BLOCK_TAGS:
            self.chunks.append("\n")
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self._tick()
        if not data:
            return
        if self._style_buf is not None:
            self._style_buf.append(data)
            return
        if self._script_depth:
            self._add_hidden(data)
            return
        if self._text_skip_depth == 0:
            self.chunks.append(data)
        if self._stack and self._stack[-1][1]:
            self._add_hidden(data)

    def handle_comment(self, data: str) -> None:
        self._tick()
        self.has_comment = True
        match = _CONDITIONAL_COMMENT_RE.match(data)
        if match:
            inner = match.group(1)
            if self.depth < MAX_RECURSION_DEPTH:
                self._merge_child(inner, self.depth + 1)
            else:
                self._mark_incomplete(f"条件注释嵌套超过 {MAX_RECURSION_DEPTH} 层")
            # 若里面还有因为外层截断而丢掉结尾 ``<![endif]-->`` 的裸条件注释标记，
            # 或内层仍然包含 ``[if `` 条件注释头，说明条件注释层级更深。
            if self.depth >= MAX_RECURSION_DEPTH or _CONDITIONAL_DEPTH_RE.search(inner):
                self._mark_incomplete(f"条件注释嵌套超过 {MAX_RECURSION_DEPTH} 层")
            return
        self._add_hidden(data)


def _run_parser(html: str, depth: int, state: dict) -> _HtmlAnalyzer:
    parser = _HtmlAnalyzer(depth, state)
    feed = parser.feed
    try:
        n = len(html)
        pos = 0
        lower_html = html.lower()
        while pos < n:
            if len(parser.rawdata) > _MAX_PENDING_RAWDATA:
                # 缓冲区里已积压 >16 KB 未闭合标签/注释：继续 feed 会让 HTMLParser
                # 每次重扫整段积压（O(n²)），close() 也一样。到此截停并标不完整。
                state["incomplete"] = True
                if not state["incomplete_reason"]:
                    state["incomplete_reason"] = "HTML 存在超长标签、属性或注释，分析未完整"
                break
            cdata = parser.cdata_elem
            if cdata:
                # style/script 是 CDATA：HTMLParser 在未遇到闭合标签前会把文本全部
                # 留在 rawdata 里（close() 也不会吐出）。这里直接找到闭合标签位置
                # 并把文本喂给 handle_data，再退出 cdata 模式交给 feed 处理闭合标签。
                if parser.rawdata:
                    pending = parser.rawdata
                    parser.rawdata = ""
                    parser.handle_data(pending)
                    pos += len(pending)
                close_pos = lower_html.find(f"</{cdata}", pos)
                end = n if close_pos < 0 else close_pos
                while pos < end:
                    step = min(end - pos, _FEED_CHUNK_CHARS)
                    parser.handle_data(html[pos : pos + step])
                    pos += step
                if close_pos < 0:
                    break
                parser.clear_cdata_mode()
                continue
            chunk = html[pos : pos + _FEED_CHUNK_CHARS]
            feed(chunk)
            pos += len(chunk)
        if len(parser.rawdata) <= _MAX_PENDING_RAWDATA:
            parser.close()
    except _HtmlAnalysisTimeout:
        state["incomplete"] = True
        if not state["incomplete_reason"]:
            state["incomplete_reason"] = "HTML 分析超过耗时上限"
    except TimeoutError:
        state["incomplete"] = True
        if not state["incomplete_reason"]:
            state["incomplete_reason"] = "HTML 分析超过耗时上限"
    except Exception:  # noqa: BLE001 - 残缺 HTML 按已解析部分返回
        pass
    try:
        parser._flush_style()
    except Exception:  # noqa: BLE001 - 样式扫描超时或异常不影响已收集部分
        pass
    return parser


def analyze_html(html: str) -> HtmlAnalysis:
    """一次解析产出可见文字、链接、隐藏文字、资源地址及分析完整性标记。"""
    result = HtmlAnalysis()
    if not isinstance(html, str) or not html:
        return result
    if len(html) > HTML_ANALYSIS_MAX_CHARS:
        result.incomplete = True
        result.incomplete_reason = "HTML 超过 512 KB，已截断分析"
    clipped = html[:HTML_ANALYSIS_MAX_CHARS]
    deadline = time.monotonic() + HTML_ANALYSIS_BUDGET_S
    state: dict = {
        "deadline": deadline,
        "calls": 0,
        "incomplete": result.incomplete,
        "incomplete_reason": result.incomplete_reason,
    }
    parser = _run_parser(clipped, 0, state)
    result.incomplete = bool(state["incomplete"])
    result.incomplete_reason = str(state["incomplete_reason"])
    result.text = _format_text(parser.chunks)
    result.links = list(parser.links)
    result.hidden = list(parser.hidden)
    result.hrefs = list(parser.hrefs)
    result.first_bad_tag = parser.first_bad_tag
    result.first_bad_attr = parser.first_bad_attr
    result.first_bad_href = parser.first_bad_href
    result.has_comment = parser.has_comment

    base = parser.base_href.strip()
    seen: set[str] = set()
    for item in parser.raw_resources:
        url = item["url"]
        resolved = url
        if base and url != base and _is_relative(url):
            try:
                resolved = urljoin(base, url)
            except Exception:  # noqa: BLE001 - 解析失败按原地址展示
                resolved = url
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)
        result.resources.append({"url": resolved, "kind": item["kind"]})
    return result


def collect_hidden_content(
    html: str,
) -> tuple[list[str], list[dict[str, str]]]:
    """从 HTML 收集（隐藏文字列表, 资源地址列表）。

    两组都按出现顺序去重；资源地址每项为 ``{"url", "kind"}``，相对地址
    已按 ``<base href>`` 解析。输入非法/残缺时不抛异常。
    """
    analysis = analyze_html(html)
    return analysis.hidden, analysis.resources


__all__ = [
    "collect_hidden_content",
    "analyze_html",
    "HtmlAnalysis",
    "HTML_ANALYSIS_MAX_CHARS",
    "HTML_ANALYSIS_BUDGET_S",
    "MAX_RECURSION_DEPTH",
]
