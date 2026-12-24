"""A1：从 HTML 收集隐藏文字与可能被收件端自动请求的资源地址。

只读模块，不改变现有 ``_html_to_text`` / ``_extract_html_links`` 的行为。
用 ``HTMLParser`` 按标签栈跟踪「是否在隐藏元素内」，void 元素不入栈；
残缺 HTML 不抛异常，按已解析部分返回；Outlook 条件注释与 ``iframe srcdoc``
里嵌的 HTML 递归收集，深度上限 3。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

MAX_RECURSION_DEPTH = 3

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

_CONDITIONAL_COMMENT_RE = re.compile(
    r"^\s*\[if\b[^\]]*\]\s*>(.*?)(?:<!\[endif\]|\[endif\])\s*$",
    re.IGNORECASE | re.DOTALL,
)

# CSS url(...) 与 @import 按出现顺序一次扫完。
_CSS_RESOURCE_RE = re.compile(
    r"@import\s+(?:url\(\s*(?:\"([^\"]*)\"|'([^']*)'|([^)'\"\s]+))\s*\)"
    r"|\"([^\"]*)\"|'([^']*)')"
    r"|url\(\s*(?:\"([^\"]*)\"|'([^']*)'|([^)'\"\s]+))\s*\)",
    re.IGNORECASE,
)
_CSS_CONTENT_RE = re.compile(
    r"content\s*:\s*((?:\s*(?:\"[^\"]*\"|'[^']*'))+)", re.IGNORECASE
)
_CSS_STRING_RE = re.compile(r"\"([^\"]*)\"|'([^']*)'")

_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none\b", re.IGNORECASE)
_VISIBILITY_HIDDEN_RE = re.compile(r"visibility\s*:\s*hidden\b", re.IGNORECASE)
_FONT_SIZE_ZERO_RE = re.compile(
    r"font-size\s*:\s*0(?:\.0+)?\s*"
    r"(?:px|em|rem|pt|pc|%|ex|ch|vw|vh)?\s*(?:!\s*important)?\s*(?:;|$)",
    re.IGNORECASE,
)
_OPACITY_ZERO_RE = re.compile(
    r"opacity\s*:\s*0(?:\.0+)?\s*(?:!\s*important)?\s*(?:;|$)",
    re.IGNORECASE,
)
_META_REFRESH_URL_RE = re.compile(
    r"url\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^;\s]+))", re.IGNORECASE
)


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


def _style_is_hidden(style: str) -> bool:
    if not style:
        return False
    return bool(
        _DISPLAY_NONE_RE.search(style)
        or _VISIBILITY_HIDDEN_RE.search(style)
        or _FONT_SIZE_ZERO_RE.search(style)
        or _OPACITY_ZERO_RE.search(style)
    )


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


class _HiddenCollector(HTMLParser):
    """收集隐藏文字与原始资源地址（相对地址留到顶层按 base href 解析）。"""

    def __init__(self, depth: int) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = depth
        self.hidden: list[str] = []
        self.raw_resources: list[dict[str, str]] = []
        self.base_href = ""
        self._hidden_seen: set[str] = set()
        self._resource_seen: set[str] = set()
        # 栈元素：(标签名, 该元素是否隐藏（含祖先）)。
        self._stack: list[tuple[str, bool]] = []
        self._style_buf: list[str] | None = None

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
        for match in _CSS_RESOURCE_RE.finditer(css):
            url = _first_group(match).strip()
            if url:
                self._add_resource_raw(url, "样式")
        for match in _CSS_CONTENT_RE.finditer(css):
            for string_match in _CSS_STRING_RE.finditer(match.group(1)):
                text = _first_group(string_match).strip()
                if text:
                    self._add_hidden(text)

    def _merge_child(self, html: str, depth: int) -> None:
        child = _parse_with_depth(html, depth)
        for item in child.hidden:
            self._add_hidden(item)
        for item in child.raw_resources:
            self._add_resource_raw(item["url"], item["kind"])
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
        tag = tag.lower()
        attrs_map = {name.lower(): (value or "") for name, value in attrs}
        self._process_attrs(tag, attrs, attrs_map)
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
        tag = tag.lower()
        attrs_map = {name.lower(): (value or "") for name, value in attrs}
        self._process_attrs(tag, attrs, attrs_map)

    def _process_attrs(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        attrs_map: dict[str, str],
    ) -> None:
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
            content = attrs_map.get("content", "")
            match = _META_REFRESH_URL_RE.search(content)
            if match:
                url = _first_group(match).strip()
                if url:
                    self._add_resource_raw(url, "跳转")
        srcdoc = attrs_map.get("srcdoc", "")
        if srcdoc.strip() and self.depth < MAX_RECURSION_DEPTH:
            self._merge_child(srcdoc, self.depth + 1)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "style":
            self._flush_style()
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if self._style_buf is not None:
            self._style_buf.append(data)
            return
        if not data:
            return
        if any(tag == "script" for tag, _hidden in self._stack):
            return
        if self._stack and self._stack[-1][1]:
            self._add_hidden(data)

    def handle_comment(self, data: str) -> None:
        match = _CONDITIONAL_COMMENT_RE.match(data)
        if match:
            if self.depth < MAX_RECURSION_DEPTH:
                self._merge_child(match.group(1), self.depth + 1)
            return
        self._add_hidden(data)


def _parse_with_depth(html: str, depth: int) -> _HiddenCollector:
    parser = _HiddenCollector(depth)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - 残缺 HTML 按已解析部分返回
        pass
    parser._flush_style()
    return parser


def collect_hidden_content(
    html: str,
) -> tuple[list[str], list[dict[str, str]]]:
    """从 HTML 收集（隐藏文字列表, 资源地址列表）。

    两组都按出现顺序去重；资源地址每项为 ``{"url", "kind"}``，相对地址
    已按 ``<base href>`` 解析。输入非法/残缺时不抛异常。
    """
    if not isinstance(html, str) or not html:
        return [], []
    parser = _parse_with_depth(html, 0)
    base = parser.base_href.strip()
    resources: list[dict[str, str]] = []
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
        resources.append({"url": resolved, "kind": item["kind"]})
    return list(parser.hidden), resources


__all__ = ["collect_hidden_content", "MAX_RECURSION_DEPTH"]
