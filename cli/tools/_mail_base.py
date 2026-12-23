"""邮箱基础常量、文本解码与账号密码辅助（mail_tools 拆分）。"""
from __future__ import annotations

import contextlib
import email
import email.header
import email.utils
import imaplib
import logging
import mimetypes
import re
import smtplib
import sqlite3
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from agent import config as _config
from agent.secrets import resolve_secret

from . import contact_tools, fail, ok, validate_params
from .imap_utf7 import decode_utf7, encode_utf7
from .mail_contacts import record_sent
from .untrusted import wrap_untrusted

logger = logging.getLogger("tools.mail_tools")

# 返回给模型的字段上限（规格：主题 / 发件人各 200 字，正文 5000 字）。
MAX_HEADER_CHARS = 200
MAX_BODY_CHARS = 5000
# mail_list 单次最多取多少封，避免一次请求拖垮会话。
MAX_LIST_LIMIT = 200
DEFAULT_LIST_LIMIT = 20

# M3：附件大小限制（单个 20MB，单封邮件总计 25MB）。
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENT_TOTAL_BYTES = 25 * 1024 * 1024
ARCHIVE_FOLDER = "Archive"

MAIL_NOT_CONFIGURED = (
    "邮箱未配置：请先在环境变量 MAIL_ACCOUNTS 中填写邮箱账号"
    "（JSON 数组，含 imap_host / smtp_host / user / password），再使用邮箱工具。"
)
MAIL_CONFIG_CORRUPT = (
    "邮箱配置文件无法解析（编码错误或不是合法 JSON），请修复或删除后重新配置"
)
MAIL_CONFIG_CORRUPT_CODE = "mail_config_corrupt"


def _mail_not_configured_error() -> dict:
    """合并后无可用账号时的失败结果：区分配置文件损坏与未配置。"""
    if _config.mail_config_file_corrupt():
        return fail(
            MAIL_CONFIG_CORRUPT,
            {"error_code": MAIL_CONFIG_CORRUPT_CODE},
        )
    return fail(MAIL_NOT_CONFIGURED)

_IMAP_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_UID_PATTERN = re.compile(rb"UID\s+(\d+)", re.IGNORECASE)
_FLAGS_PATTERN = re.compile(rb"FLAGS\s+\(([^)]*)\)", re.IGNORECASE)
_SEEN_FLAG = "\\SEEN"

# HTML 里这些标签在文本化时补换行，避免段落/列表粘成一行。
_BLOCK_TAGS = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl",
        "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
        "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p",
        "pre", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
        "ul",
    }
)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _truncate(value: str, limit: int) -> str:
    """把字符串截到 ``limit`` 个字符（不追加省略号，避免污染邮件正文）。"""
    return value if len(value) <= limit else value[:limit]


def _coerce_int(value: Any, default: int) -> int:
    """把参数里的整数（或纯数字字符串）转成 int；其它类型回退默认值。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("+").isdigit():
            return int(text)
    return default


def _account_password(account: dict[str, Any]) -> str:
    """读取账号密码；以 ``secret://`` 开头时从系统凭据库解析。"""
    raw = account.get(_config.MAIL_PASSWORD_KEY)
    if not isinstance(raw, str) or not raw:
        return ""
    return resolve_secret(raw)


def _sanitize_error(exc: BaseException, account: dict[str, Any]) -> str:
    """把异常转成可读文本，并确保密码不会随异常消息泄漏。"""
    text = str(exc).strip() or exc.__class__.__name__
    password = _account_password(account)
    if password and password in text:
        text = text.replace(password, "***")
    return text


def _decode_header_value(value: Any) -> str:
    """按 RFC 2047 解码邮件头（中文主题 / 发件人名）。

    参数 ``value`` 可以是 None、str 或 ``email.header.Header``。
    返回解码后的字符串；未知编码按 utf-8 → gb18030 → latin-1 依次回退。
    """
    if value is None:
        return ""
    if isinstance(value, email.header.Header):
        return str(value).strip()
    raw = str(value)
    try:
        parts = email.header.decode_header(raw)
    except Exception:  # noqa: BLE001 - 畸形邮件头按原文返回
        return raw.strip()

    chunks: list[str] = []
    for part, charset in parts:
        if not isinstance(part, bytes):
            chunks.append(str(part))
            continue
        decoded = False
        for candidate in (charset, "utf-8", "gb18030"):
            if not candidate:
                continue
            try:
                chunks.append(part.decode(candidate, errors="replace"))
                decoded = True
                break
            except (LookupError, UnicodeError):
                continue
        if not decoded:
            chunks.append(part.decode("utf-8", errors="replace"))
    return "".join(chunks).strip()


def _decode_part_payload(part: email.message.Message) -> str:
    """解码单个 MIME 部件的正文，编码未知时按 utf-8 / gb18030 回退。"""
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""

    charset = part.get_content_charset() or "utf-8"
    for candidate in (charset, "utf-8", "gb18030"):
        try:
            return payload.decode(candidate, errors="replace")
        except (LookupError, UnicodeError):
            continue
    return payload.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# HTML → 纯文本（标准库 HTMLParser，不用正则硬删标签）
# ---------------------------------------------------------------------------
class _HTMLTextExtractor(HTMLParser):
    """把 HTML 转成可读纯文本：跳过 script/style，块级标签补换行。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag.lower() in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        """返回归一化后的文本：行内空白压缩为单空格，连续空行压成一个。"""
        raw = "".join(self._chunks)
        lines = [
            re.sub(r"[ \t\f\v ]+", " ", line).strip()
            for line in raw.splitlines()
        ]
        cleaned: list[str] = []
        for line in lines:
            if not line:
                if cleaned and cleaned[-1] != "":
                    cleaned.append("")
                continue
            cleaned.append(line)
        return "\n".join(cleaned).strip()


def _html_to_text(html: str) -> str:
    """用 HTMLParser 把 HTML 转为纯文本；解析异常时返回已收集的部分。"""
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - 残缺 HTML 不应让整封信读取失败
        pass
    return parser.text()


class _HTMLAttrExtractor(HTMLParser):
    """收集 HTML 里所有 href / src 属性的目标地址（去重、保持出现顺序）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._links: list[str] = []
        self._seen: set[str] = set()

    def _collect(self, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name.lower() not in ("href", "src"):
                continue
            link = str(value or "").strip()
            if link and link not in self._seen:
                self._seen.add(link)
                self._links.append(link)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del tag
        self._collect(attrs)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        del tag
        self._collect(attrs)

    def links(self) -> list[str]:
        return list(self._links)


def _extract_html_links(html: str) -> list[str]:
    """提取 HTML 正文中全部链接与资源地址（href / src），按出现顺序去重。"""
    parser = _HTMLAttrExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - 残缺 HTML 不应让预览失败
        pass
    return parser.links()


def _extract_body_text(message: email.message.Message) -> str:
    """按 text/plain 优先、text/html（去标签）兜底的顺序抽取正文。"""
    if not message.is_multipart():
        content_type = message.get_content_type()
        if content_type == "text/plain":
            # 邮件正文常带结尾换行，去掉尾部空白让返回更干净。
            return _decode_part_payload(message).rstrip()
        if content_type == "text/html":
            return _html_to_text(_decode_part_payload(message))
        return ""

    plain = ""
    html = ""
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disposition or part.get_filename():
            continue
        content_type = part.get_content_type()
        if content_type == "text/plain" and not plain:
            plain = _decode_part_payload(part)
        elif content_type == "text/html" and not html:
            html = _html_to_text(_decode_part_payload(part))

    if plain.strip():
        return plain.rstrip()
    if html.strip():
        return html
    return (plain or html).rstrip()
