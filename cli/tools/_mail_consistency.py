"""A3：mail_send 预览的 HTML 白名单一致性判断（替代「隐藏文字+子串匹配」）。

「一致」必须同时满足：
1. HTML 只含白名单标签与属性（``a`` 的 ``href`` 且只能是 http/https/mailto，
   ``meta`` 的 ``charset``），且没有注释；
2. ``body`` 非空，且与 HTML 可见文字规范化后相同；
3. 每个 ``href`` 都作为一个完整的地址出现在 ``body`` 里（按空白与中文标点
   切词逐个精确比较，``mailto:`` 去前缀后比较）。
任一不满足返回 ``(False, 第一条原因)``；分析未完成/截断也一律判不一致。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from ._html_hidden import HtmlAnalysis

WHITELIST_TAGS = frozenset(
    {
        "html", "head", "body", "meta", "p", "br", "div", "span", "b",
        "strong", "i", "em", "u", "ul", "ol", "li", "a", "table", "thead",
        "tbody", "tr", "td", "th", "blockquote", "h1", "h2", "h3", "h4",
        "h5", "h6", "hr",
    }
)
_ALLOWED_HREF_RE = re.compile(r"^(?:https?://|mailto:)", re.IGNORECASE)
# 按空白与中文标点切词（不切 '.'、':'、'@'，保留完整 URL 与邮箱地址）。
_WORD_SPLIT_RE = re.compile(r"[\s，。、；：！？（）【】《》「」『』…—·“”‘’]+")


def check_tag_whitelist(
    tag: str, attrs: list[tuple[str, str | None]]
) -> tuple[str, str, str]:
    """检查单个标签是否在白名单内，返回 ``(bad_tag, bad_attr, bad_href)``。"""
    tag_l = tag.lower()
    if tag_l not in WHITELIST_TAGS:
        return tag_l, "", ""
    for raw_name, raw_value in attrs:
        name = (raw_name or "").lower()
        if tag_l == "meta" and name == "charset":
            continue
        if tag_l == "a" and name == "href":
            value = str(raw_value or "").strip()
            if not _ALLOWED_HREF_RE.match(value):
                return "", "", value
            continue
        return "", f"{tag_l} 标签的 {name} 属性", ""
    return "", "", ""


def _normalize_ws(text: str) -> str:
    """比较 HTML 转文字与纯文本正文时压缩空白，避免排版差异误报不一致。"""
    return re.sub(r"\s+", " ", text or "").strip()


def _body_words(body_text: str) -> set[str]:
    words: set[str] = set()
    for word in _WORD_SPLIT_RE.split(body_text or ""):
        if not word:
            continue
        words.add(word)
        if word[:7].lower() == "mailto:":
            words.add(word[7:])
    return words


def _url_in_words(url: str, words: set[str]) -> bool:
    candidate = url.strip()
    if candidate[:7].lower() == "mailto:":
        candidate = candidate[7:]
    if not candidate:
        return False
    return candidate in words


def evaluate_html_consistency(
    body_text: str, analysis: "HtmlAnalysis"
) -> tuple[bool, str]:
    """返回 ``(是否一致, 不一致的第一条原因)``。"""
    if analysis.incomplete:
        return False, analysis.incomplete_reason or "HTML 分析未完成"
    if analysis.first_bad_tag:
        return False, f"含不在白名单里的标签 {analysis.first_bad_tag}"
    if analysis.first_bad_attr:
        return False, f"含不在白名单里的属性：{analysis.first_bad_attr}"
    if analysis.first_bad_href:
        return False, f"链接地址不在允许的协议内：{analysis.first_bad_href}"
    if analysis.has_comment:
        return False, "含 HTML 注释"
    if not body_text.strip():
        return False, "纯文本正文为空"
    if _normalize_ws(body_text) != _normalize_ws(analysis.text):
        return False, "HTML 可见文字与纯文本正文不同"
    # 地址切词在空白归一化后的文本上进行（换行已变成空格，中文括号后接地址仍能切开）。
    words = _body_words(analysis.text)
    for item in analysis.resources:
        # 非 a[href] 的资源（图片、样式、跳转等）在白名单 HTML 里本就不会出现，
        # 一旦出现说明标签/属性已不在白名单；这里统一按地址核对兜底。
        url = str(item.get("url") or "")
        if not _url_in_words(url, words):
            return False, f"链接 {url} 不在纯文本里"
    return True, ""


__all__ = [
    "WHITELIST_TAGS",
    "check_tag_whitelist",
    "evaluate_html_consistency",
]
