"""邮箱接入（阶段 D′ D1）：IMAP 只读列信 / 读信 + SMTP 受控发信。

账号来自环境变量 ``MAIL_ACCOUNTS``（解析见 :func:`agent.config.get_mail_accounts`）。
只使用标准库 ``imaplib`` / ``smtplib`` / ``email``，不引入新依赖。

安全约定：
- 密码只用于 ``login()``，绝不写日志、绝不放进任何工具返回值；
- 列信 / 读信统一用 ``BODY.PEEK[]``，不会把邮件标记为已读；
- 所有网络错误都转成可读的 ``fail()`` 结果，不向调用方抛异常。
"""
from __future__ import annotations

import contextlib
import email
import email.header
import email.utils
import imaplib
import logging
import re
import smtplib
import sqlite3
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from html.parser import HTMLParser
from typing import Any

from agent import config as _config
from agent.secrets import resolve_secret

from . import fail, ok, validate_params
from .imap_utf7 import decode_utf7, encode_utf7
from .mail_contacts import record_sent

logger = logging.getLogger(__name__)

# 返回给模型的字段上限（规格：主题 / 发件人各 200 字，正文 5000 字）。
MAX_HEADER_CHARS = 200
MAX_BODY_CHARS = 5000
# mail_list 单次最多取多少封，避免一次请求拖垮会话。
MAX_LIST_LIMIT = 200
DEFAULT_LIST_LIMIT = 20

MAIL_NOT_CONFIGURED = (
    "邮箱未配置：请先在环境变量 MAIL_ACCOUNTS 中填写邮箱账号"
    "（JSON 数组，含 imap_host / smtp_host / user / password），再使用邮箱工具。"
)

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


# ---------------------------------------------------------------------------
# 账号与连接
# ---------------------------------------------------------------------------
def _resolve_account(
    params: dict,
) -> tuple[dict[str, Any] | None, dict | None]:
    """按 ``account`` 参数取账号：缺省用第一个，找不到返回可读错误。"""
    raw_name = params.get("account")
    if raw_name is not None and not isinstance(raw_name, str):
        return None, fail("account 必须是字符串（MAIL_ACCOUNTS 里的 name）")

    accounts = _config.get_mail_accounts()
    if not accounts:
        return None, fail(MAIL_NOT_CONFIGURED)

    name = (raw_name or "").strip()
    if not name:
        return accounts[0], None
    for account in accounts:
        if account.get("name") == name:
            return account, None

    available = "、".join(str(item.get("name")) for item in accounts)
    return None, fail(f"未找到邮箱账号 {name!r}；已配置：{available}")


def _open_imap(account: dict[str, Any]) -> imaplib.IMAP4:
    """建立 IMAP 连接；``ssl=false`` 时要求服务器支持 STARTTLS。"""
    host = str(account.get("imap_host") or "")
    port = _coerce_int(account.get("imap_port"), _config.MAIL_IMAP_DEFAULT_PORT)
    timeout = _config.get_mail_timeout()
    if account.get("ssl", True):
        return imaplib.IMAP4_SSL(host, port, timeout=timeout)
    conn = imaplib.IMAP4(host, port, timeout=timeout)
    try:
        conn.starttls()
    except Exception:
        _close_imap(conn)
        raise
    return conn


def _close_imap(conn: Any) -> None:
    """尽力关闭 IMAP 连接，任何清理异常都不影响已得到的结果。"""
    with contextlib.suppress(Exception):
        conn.logout()
        return
    with contextlib.suppress(Exception):
        conn.shutdown()


def _imap_login(conn: Any, account: dict[str, Any]) -> None:
    """用账号密码登录；密码缺失时给出明确错误（不回显密码）。"""
    user = str(account.get("user") or "")
    password = _account_password(account)
    if not password:
        raise RuntimeError("账号未配置密码")
    conn.login(user, password)
    _send_imap_id(conn)


def _send_imap_id(conn: Any) -> None:
    """登录后、任何 SELECT 之前发 RFC 2971 的 IMAP ID。

    网易 163/126 要求客户端在 SELECT 前声明身份，否则返回
    ``Unsafe Login. Please contact kefu@188.com``。其它服务器会忽略
    这条命令。内容不能为空——空 ``ID ()`` 网易照样拒绝。
    失败只记 warning，不中断登录。
    """
    import imaplib

    # 把 ID 登记为 AUTH / SELECTED 状态下可用的命令，否则 _simple_command
    # 会因为不在 imaplib.Commands 里而抛异常。
    imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
    from agent import __version__

    fields = ("name", "personal-agent", "version", __version__, "vendor", "personal-agent")
    try:
        conn._simple_command("ID", '("' + '" "'.join(fields) + '")')
    except Exception as exc:  # noqa: BLE001 - ID 失败不影响后续操作
        logger.warning("IMAP ID 发送失败（已忽略）：%s", exc)


def _open_smtp(account: dict[str, Any]) -> smtplib.SMTP:
    """建立 SMTP 连接；``ssl=false`` 时使用 STARTTLS。"""
    host = str(account.get("smtp_host") or "")
    port = _coerce_int(account.get("smtp_port"), _config.MAIL_SMTP_DEFAULT_PORT)
    timeout = _config.get_mail_timeout()
    if account.get("ssl", True):
        return smtplib.SMTP_SSL(host, port, timeout=timeout)
    conn = smtplib.SMTP(host, port, timeout=timeout)
    try:
        conn.ehlo()
        conn.starttls()
        conn.ehlo()
    except Exception:
        with contextlib.suppress(Exception):
            conn.close()
        raise
    return conn


def _close_smtp(conn: Any) -> None:
    """尽力关闭 SMTP 连接（quit 失败再 close）。"""
    try:
        conn.quit()
        return
    except Exception:  # noqa: BLE001 - 连接可能已在报错时断开
        with contextlib.suppress(Exception):
            conn.close()


# ---------------------------------------------------------------------------
# IMAP 搜索 / 抓取
# ---------------------------------------------------------------------------
def _imap_since(value: str) -> str | None:
    """把 ``YYYY-MM-DD`` 转成 IMAP 的 ``dd-Mon-YYYY``；格式非法返回 None。"""
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError:
        return None
    month = _IMAP_MONTHS[parsed.month - 1]
    return f"{parsed.day:02d}-{month}-{parsed.year:04d}"


def _search_uids(conn: Any, *, unread_only: bool, since: str | None) -> list[int]:
    """按 UID 搜索 INBOX，返回倒序 UID 列表（最新的在前）。"""
    criteria: list[str] = []
    if unread_only:
        criteria.append("UNSEEN")
    if since:
        criteria.append(f"SINCE {since}")
    if not criteria:
        criteria.append("ALL")

    typ, data = conn.uid("SEARCH", None, *criteria)
    if typ != "OK":
        raise RuntimeError(f"IMAP 搜索失败（{typ}）")

    uids: set[int] = set()
    for chunk in data or []:
        if isinstance(chunk, bytes):
            text = chunk.decode("ascii", errors="ignore")
        elif isinstance(chunk, str):
            text = chunk
        else:
            continue
        for token in text.split():
            if token.isdigit():
                uids.add(int(token))
    return sorted(uids, reverse=True)


def _extract_fetch_payload(data: Any) -> tuple[bytes, set[str], int | None]:
    """从 imaplib.uid('FETCH') 的响应里取出原始报文、FLAGS 与 UID。

    正常响应形如 ``[(b'1 (UID 3 FLAGS (\\\\Seen) BODY[] {123}', b'...'), b')']``；
    这里只认第一个带二元组的条目，找不到时返回空报文。
    """
    items = data if isinstance(data, (list, tuple)) else [data]
    raw = b""
    meta = b""
    for item in items:
        if not (isinstance(item, tuple) and len(item) >= 2):
            continue
        head, body = item[0], item[1]
        if isinstance(head, str):
            meta = head.encode("utf-8", errors="replace")
        elif isinstance(head, (bytes, bytearray)):
            meta = bytes(head)
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        elif isinstance(body, str):
            raw = body.encode("utf-8", errors="replace")
        break

    uid: int | None = None
    flags: set[str] = set()
    if meta:
        match = _UID_PATTERN.search(meta)
        if match:
            uid = int(match.group(1))
        flag_match = _FLAGS_PATTERN.search(meta)
        if flag_match:
            flags = {
                token.decode("ascii", errors="ignore").upper()
                for token in flag_match.group(1).split()
            }
    return raw, flags, uid


def _fetch_raw(conn: Any, uid: int) -> tuple[bytes, set[str]]:
    """按 UID 取整封（BODY.PEEK[]，不标记已读）。"""
    typ, data = conn.uid("FETCH", str(uid), "(UID FLAGS BODY.PEEK[])")
    if typ != "OK":
        raise RuntimeError(f"IMAP 读取失败（{typ}）")
    raw, flags, _ = _extract_fetch_payload(data)
    return raw, flags


def _open_inbox(conn: Any, folder: str = "INBOX") -> None:
    """以只读方式选择指定文件夹（默认 INBOX，不改变任何邮件标志）。

    ``folder`` 是 Unicode 名称，发往服务器前做 IMAP modified UTF-7 编码。
    """
    mailbox = encode_utf7(folder)
    typ, _ = conn.select(mailbox, readonly=True)
    if typ != "OK":
        raise RuntimeError(f"无法打开文件夹 {folder}（{typ}）")


def _normalize_folder(value: Any) -> tuple[str | None, str | None]:
    """校验 folder 参数；省略/空字符串返回 INBOX。"""
    if value is None:
        return "INBOX", None
    if not isinstance(value, str):
        return None, "folder 必须是字符串"
    folder = value.strip()
    return (folder or "INBOX"), None


# ---------------------------------------------------------------------------
# 工具 1：mail_list（只读）
# ---------------------------------------------------------------------------
def mail_list(params: dict) -> dict:
    """列出邮箱 INBOX 的最近若干封邮件（只读，不标记已读）。

    参数：params = {
        "account": str | None（默认第一个账号）,
        "folder": str（可选，默认 INBOX）,
        "limit": int（默认 20，最大 200）,
        "unread_only": bool（默认 False）,
        "since": "YYYY-MM-DD" | None,
    }
    返回：成功时 data = {"account", "count", "messages": [{uid, from,
          subject, date, seen}, ...]}，按 UID 倒序（最新在前）。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    folder, folder_error = _normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        return fail(folder_error or "folder 无效")

    limit = _coerce_int(checked.get("limit"), DEFAULT_LIST_LIMIT)
    limit = max(1, min(limit, MAX_LIST_LIMIT))
    unread_only = checked.get("unread_only", False)
    if not isinstance(unread_only, bool):
        return fail("unread_only 必须是布尔值")
    since_value = checked.get("since")
    since = None
    if since_value is not None:
        if not isinstance(since_value, str):
            return fail("since 必须是 YYYY-MM-DD 格式的字符串")
        since = _imap_since(since_value)
        if since is None:
            return fail("since 格式不正确，应为 YYYY-MM-DD")

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn, folder)
        uids = _search_uids(conn, unread_only=unread_only, since=since)[:limit]

        messages: list[dict[str, Any]] = []
        for uid in uids:
            raw, flags = _fetch_raw(conn, uid)
            if not raw:
                continue
            seen = _SEEN_FLAG in flags
            # 服务端已按 UNSEEN 过滤；这里再拦一次，防止服务器忽略条件。
            if unread_only and seen:
                continue
            message = email.message_from_bytes(raw)
            messages.append(
                {
                    "uid": uid,
                    "from": _truncate(
                        _decode_header_value(message.get("From")), MAX_HEADER_CHARS
                    ),
                    "subject": _truncate(
                        _decode_header_value(message.get("Subject")), MAX_HEADER_CHARS
                    ),
                    "date": _truncate(
                        _decode_header_value(message.get("Date")), MAX_HEADER_CHARS
                    ),
                    "seen": seen,
                }
            )
        return ok(
            {
                "account": account["name"],
                "folder": folder,
                "count": len(messages),
                "messages": messages,
            },
            f"已读取 {len(messages)} 封邮件",
        )
    except Exception as exc:  # noqa: BLE001 - 网络/认证失败统一转可读错误
        reason = _sanitize_error(exc, account)
        return fail(f"读取邮箱 {account.get('name')} 失败：{reason}（请检查账号、授权码与网络）")
    finally:
        if conn is not None:
            _close_imap(conn)


# ---------------------------------------------------------------------------
# 工具 2：mail_read（只读）
# ---------------------------------------------------------------------------
def mail_read(params: dict) -> dict:
    """读取指定 UID 的整封邮件（只读，不标记已读）。

    参数：params = {"account": str | None, "uid": int, "folder": str（可选，默认 INBOX）}。
    返回：成功时 data = {"account", "uid", "subject", "from", "to", "date",
          "text", "truncated"}；正文优先 text/plain，没有则取 text/html 去标签，
          截断到 5000 字。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    uid = _coerce_int(checked.get("uid"), -1)
    if uid <= 0:
        return fail("uid 必须是正整数")
    folder, folder_error = _normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        return fail(folder_error or "folder 无效")

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn, folder)
        raw, _flags = _fetch_raw(conn, uid)
        if not raw:
            return fail(f"未找到 uid={uid} 的邮件")

        message = email.message_from_bytes(raw)
        text = _extract_body_text(message)
        return ok(
            {
                "account": account["name"],
                "folder": folder,
                "uid": uid,
                "subject": _truncate(
                    _decode_header_value(message.get("Subject")), MAX_HEADER_CHARS
                ),
                "from": _truncate(
                    _decode_header_value(message.get("From")), MAX_HEADER_CHARS
                ),
                "to": _truncate(
                    _decode_header_value(message.get("To")), MAX_HEADER_CHARS
                ),
                "date": _truncate(
                    _decode_header_value(message.get("Date")), MAX_HEADER_CHARS
                ),
                "text": _truncate(text, MAX_BODY_CHARS),
                "truncated": len(text) > MAX_BODY_CHARS,
            },
            f"已读取邮件 uid={uid}",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(f"读取邮箱 {account.get('name')} 失败：{reason}（请检查账号、授权码与网络）")
    finally:
        if conn is not None:
            _close_imap(conn)


# ---------------------------------------------------------------------------
# 工具 3：mail_send（mutating，需确认）
# ---------------------------------------------------------------------------
def _parse_recipients(value: Any) -> tuple[list[str], str | None]:
    """解析逗号分隔的收件人列表并做最小格式校验（必须含 @）。"""
    if isinstance(value, str):
        candidates = [item.strip() for item in value.split(",")]
    elif isinstance(value, list):
        candidates = [str(item).strip() for item in value]
    else:
        return [], "to 必须是逗号分隔的邮箱地址字符串"

    recipients = [item for item in candidates if item]
    if not recipients:
        return [], "收件人 to 不能为空"
    for address in recipients:
        local, sep, domain = address.rpartition("@")
        if not sep or not local or not domain:
            return [], f"收件人地址格式不正确：{address}"
    return recipients, None


def mail_send(params: dict) -> dict:
    """发送一封纯文本邮件（SMTP_SSL / STARTTLS，UTF-8 编码）。

    参数：params = {"account": str | None, "to": str, "subject": str,
          "body": str}；to 支持逗号分隔多个地址。
    返回：成功时 data = {"message_id", "to": [...]}；失败时为可读错误。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    recipients, recipient_error = _parse_recipients(checked.get("to"))
    if recipient_error is not None:
        return fail(recipient_error)

    subject = checked.get("subject", "")
    if not isinstance(subject, str):
        return fail("subject 必须是字符串")
    body = checked.get("body", "")
    if not isinstance(body, str):
        return fail("body 必须是字符串")
    password = _account_password(account)
    if not password:
        return fail(f"邮箱账号 {account.get('name')} 未配置密码")

    user = str(account.get("user") or "")
    message = EmailMessage()
    message["From"] = user
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    domain = user.rpartition("@")[2]
    message_id = make_msgid(domain=domain) if domain else make_msgid()
    message["Message-ID"] = message_id
    message.set_content(body, charset="utf-8")

    server = None
    try:
        server = _open_smtp(account)
        server.login(user, password)
        server.send_message(message)
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(f"发送邮件失败：{reason}（请检查账号、授权码与网络）")
    finally:
        if server is not None:
            _close_smtp(server)

    record_sent(recipients)
    return ok(
        {"message_id": message_id, "to": recipients},
        f"邮件已发送到 {len(recipients)} 个收件人",
    )


# ---------------------------------------------------------------------------
# 工具 4：mail_accounts（只读）
# ---------------------------------------------------------------------------
def mail_accounts(params: dict) -> dict:
    """列出已配置的邮箱账号，只返回 name / user / imap_host，绝不返回密码。

    参数：params 必须为 dict（可忽略内容）。
    返回：成功时 data = {"accounts": [{name, user, imap_host}, ...], "count"}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    accounts = _config.get_mail_accounts()
    if not accounts:
        return fail(MAIL_NOT_CONFIGURED)

    items = [
        {
            "name": str(account.get("name")),
            "user": str(account.get("user")),
            "imap_host": str(account.get("imap_host")),
        }
        for account in accounts
    ]
    return ok({"accounts": items, "count": len(items)}, f"已配置 {len(items)} 个邮箱账号")


# ---------------------------------------------------------------------------
# H5：邮箱配置向导（服务商预设 + 连接测试）
# ---------------------------------------------------------------------------
MAIL_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "163": {
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "hint": "网页版 163 邮箱 → 设置 → POP3/SMTP/IMAP → 开启 IMAP/SMTP 服务并获取授权码",
    },
    "126": {
        "imap_host": "imap.126.com",
        "imap_port": 993,
        "smtp_host": "smtp.126.com",
        "smtp_port": 465,
        "hint": "网页版 126 邮箱 → 设置 → POP3/SMTP/IMAP → 开启 IMAP/SMTP 服务并获取授权码",
    },
    "qq": {
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "hint": "QQ 邮箱 → 设置 → 账户 → 开启 POP3/SMTP 服务 → 生成授权码",
    },
    "gmail": {
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "hint": "Google 账号 → 安全性 → 开启两步验证后生成应用专用密码",
    },
    "outlook": {
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "hint": "Microsoft 账号 → 安全性 → 高级安全选项 → 创建应用密码（SMTP 用 STARTTLS，ssl=false）",
    },
}


def mail_test(account_dict: dict) -> dict:
    """测试一份邮箱账号配置的 IMAP 连接（不写入任何配置，密码不落日志）。

    流程：建立 IMAP 连接 → 登录 → 发 IMAP ID → SELECT INBOX（只读）→ 立即 LOGOUT。
    参数：account_dict 为账号字典（user / imap_host / imap_port / password / ssl 等）。
    返回：成功 {"ok": True, "data": {"account"}, "message": "连接成功"}；
          失败为可读错误（已脱敏，绝不包含密码）。
    """
    if not isinstance(account_dict, dict):
        return fail("账号配置必须是 JSON 对象")
    prepared = dict(account_dict)
    if not prepared.get("smtp_host"):
        # mail_test 只测 IMAP；补齐 smtp_host 只为复用统一归一化逻辑。
        prepared["smtp_host"] = prepared.get("imap_host")
    account = _config._normalize_mail_account(prepared, 0)
    if account is None:
        return fail("邮箱账号配置不完整：需要 user 与 imap_host")

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn)
        return ok({"account": str(account.get("name") or "")}, "连接成功")
    except Exception as exc:  # noqa: BLE001 - 连接/认证失败统一转可读错误
        reason = _sanitize_error(exc, account)
        return fail(f"IMAP 连接失败：{reason}")
    finally:
        if conn is not None:
            _close_imap(conn)


# ---------------------------------------------------------------------------
# M1：多文件夹（LIST + modified UTF-7 解码）
# ---------------------------------------------------------------------------
_LIST_RE = re.compile(
    r"^\((?P<flags>[^)]*)\)\s+(?P<delim>\"(?:[^\"\\]|\\.)*\"|NIL)\s+(?P<name>.*)$",
    re.DOTALL,
)


def _unescape_imap_quoted(text: str) -> str:
    """去掉 IMAP quoted-string 的两侧引号并处理反斜杠转义。"""
    value = text.strip()
    if value.startswith('"'):
        chars: list[str] = []
        index = 1
        while index < len(value):
            ch = value[index]
            if ch == "\\" and index + 1 < len(value):
                chars.append(value[index + 1])
                index += 2
                continue
            if ch == '"':
                break
            chars.append(ch)
            index += 1
        return "".join(chars)
    return value


def _parse_list_entry(raw: Any) -> dict[str, Any] | None:
    """解析一行 IMAP LIST 响应为文件夹信息 dict。"""
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        return None
    match = _LIST_RE.match(text.strip())
    if not match:
        return None
    flags = [token for token in match.group("flags").split() if token]
    delim_token = match.group("delim")
    delimiter = None if delim_token.upper() == "NIL" else _unescape_imap_quoted(delim_token)
    encoded_name = _unescape_imap_quoted(match.group("name"))
    name = decode_utf7(encoded_name)
    return {
        "name": name,
        "raw": encoded_name,
        "delimiter": delimiter,
        "flags": flags,
    }


def mail_list_folders(params: Any = None) -> dict:
    """列出邮箱文件夹（只读）：IMAP ``LIST "" "*"``，名称按 modified UTF-7 解码。

    参数：params 可为 None 或 {"account": str | None}。
    返回：data = {"account", "count", "folders": [{name, raw, delimiter, flags}], "names"}。
    """
    if params is None:
        params = {}
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")
    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        typ, data = conn.list()
        if typ != "OK":
            raise RuntimeError(f"IMAP LIST 失败（{typ}）")
        folders: list[dict[str, Any]] = []
        for item in data or []:
            parsed = _parse_list_entry(item)
            if parsed is not None:
                folders.append(parsed)
        return ok(
            {
                "account": account["name"],
                "count": len(folders),
                "folders": folders,
                "names": [item["name"] for item in folders],
            },
            f"共 {len(folders)} 个文件夹",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(
            f"读取邮箱 {account.get('name')} 文件夹失败：{reason}"
            "（请检查账号、授权码与网络）"
        )
    finally:
        if conn is not None:
            _close_imap(conn)


# ---------------------------------------------------------------------------
# M2：邮件搜索（IMAP SEARCH CHARSET UTF-8，失败退回本地 FTS5 trigram 索引）
# ---------------------------------------------------------------------------
MAIL_INDEX_FILENAME = "mail_index.sqlite"
LOCAL_FETCH_LIMIT = 500
DEFAULT_SEARCH_LIMIT = 50
MAX_SEARCH_LIMIT = 200
_TRIGRAM_MIN_CHARS = 3

_MAIL_INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_cache (
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uid INTEGER NOT NULL,
    from_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    date_text TEXT NOT NULL DEFAULT '',
    date_ts REAL,
    body TEXT NOT NULL DEFAULT '',
    cached_at REAL NOT NULL,
    PRIMARY KEY (account, folder, uid)
);
CREATE VIRTUAL TABLE IF NOT EXISTS mail_cache_fts USING fts5(
    account UNINDEXED,
    folder UNINDEXED,
    uid UNINDEXED,
    from_addr,
    subject,
    body,
    tokenize='trigram'
);
"""


def _mail_index_path():
    from agent.memory.paths import data_dir

    return data_dir() / MAIL_INDEX_FILENAME


def _open_mail_index() -> sqlite3.Connection:
    path = _mail_index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.executescript(_MAIL_INDEX_SCHEMA)
    return conn


def _parse_uid_response(data: Any) -> list[int]:
    """把 SEARCH 响应解析为 UID 列表（倒序，最新在前）。"""
    uids: set[int] = set()
    chunks = data if isinstance(data, (list, tuple)) else [data]
    for chunk in chunks:
        if isinstance(chunk, (bytes, bytearray)):
            text = bytes(chunk).decode("ascii", errors="ignore")
        elif isinstance(chunk, str):
            text = chunk
        else:
            continue
        for token in text.split():
            if token.isdigit():
                uids.add(int(token))
    return sorted(uids, reverse=True)


def _escape_imap_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _date_timestamp(date_text: str) -> float | None:
    try:
        parsed = email.utils.parsedate_to_datetime(date_text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    try:
        return float(parsed.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _message_summary(raw: bytes, uid: int, seen: bool = False) -> dict[str, Any]:
    message = email.message_from_bytes(raw)
    return {
        "uid": uid,
        "from": _truncate(_decode_header_value(message.get("From")), MAX_HEADER_CHARS),
        "subject": _truncate(
            _decode_header_value(message.get("Subject")), MAX_HEADER_CHARS
        ),
        "date": _truncate(_decode_header_value(message.get("Date")), MAX_HEADER_CHARS),
        "seen": bool(seen),
    }


def _cache_recent_messages(
    conn: Any,
    account_name: str,
    folder: str,
) -> None:
    """拉取最近 500 封邮件并写入本地 SQLite FTS5（trigram）索引。"""
    typ, data = conn.uid("SEARCH", "ALL")
    if typ != "OK":
        typ, data = conn.uid("SEARCH", None, "ALL")
    if typ != "OK":
        raise RuntimeError(f"IMAP 拉取最近邮件失败（{typ}）")
    uids = _parse_uid_response(data)[:LOCAL_FETCH_LIMIT]

    index = _open_mail_index()
    try:
        with index:
            index.execute(
                "DELETE FROM mail_cache WHERE account = ? AND folder = ?",
                (account_name, folder),
            )
            index.execute(
                "DELETE FROM mail_cache_fts WHERE account = ? AND folder = ?",
                (account_name, folder),
            )
            now = time.time()
            for uid in uids:
                raw, _flags = _fetch_raw(conn, uid)
                if not raw:
                    continue
                message = email.message_from_bytes(raw)
                from_addr = _truncate(
                    _decode_header_value(message.get("From")), MAX_HEADER_CHARS
                )
                subject = _truncate(
                    _decode_header_value(message.get("Subject")), MAX_HEADER_CHARS
                )
                date_text = _truncate(
                    _decode_header_value(message.get("Date")), MAX_HEADER_CHARS
                )
                date_ts = _date_timestamp(date_text)
                body = _truncate(_extract_body_text(message), 20000)
                cursor = index.execute(
                    """
                    INSERT INTO mail_cache(
                        account, folder, uid, from_addr, subject,
                        date_text, date_ts, body, cached_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_name,
                        folder,
                        int(uid),
                        from_addr,
                        subject,
                        date_text,
                        date_ts,
                        body,
                        now,
                    ),
                )
                index.execute(
                    """
                    INSERT INTO mail_cache_fts(
                        rowid, account, folder, uid, from_addr, subject, body
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cursor.lastrowid,
                        account_name,
                        folder,
                        int(uid),
                        from_addr,
                        subject,
                        body,
                    ),
                )
    finally:
        index.close()


def _local_search(
    conn: Any,
    account_name: str,
    folder: str,
    *,
    query: str,
    from_addr: str,
    subject: str,
    since_ts: float | None,
    limit: int,
) -> list[dict[str, Any]]:
    _cache_recent_messages(conn, account_name, folder)
    index = _open_mail_index()
    try:
        filters: list[str] = []
        params: list[Any] = []
        if from_addr:
            filters.append("lower(m.from_addr) LIKE ? ESCAPE '\\'")
            params.append(f"%{_like_escape(from_addr.lower())}%")
        if subject:
            filters.append("lower(m.subject) LIKE ? ESCAPE '\\'")
            params.append(f"%{_like_escape(subject.lower())}%")
        if since_ts is not None:
            filters.append("m.date_ts IS NOT NULL AND m.date_ts >= ?")
            params.append(since_ts)
        extra = (" AND " + " AND ".join(filters)) if filters else ""

        if query and len(query) >= _TRIGRAM_MIN_CHARS:
            match_expr = '"' + query.replace('"', '""') + '"'
            sql = (
                "SELECT m.uid, m.from_addr, m.subject, m.date_text "
                "FROM mail_cache_fts "
                "JOIN mail_cache m ON m.rowid = mail_cache_fts.rowid "
                "WHERE mail_cache_fts MATCH ? "
                "AND mail_cache_fts.account = ? AND mail_cache_fts.folder = ?"
                + extra
                + " ORDER BY m.date_ts DESC, m.uid DESC LIMIT ?"
            )
            rows = index.execute(
                sql, [match_expr, account_name, folder, *params, limit]
            ).fetchall()
        else:
            query_filter = ""
            query_params: list[Any] = []
            if query:
                pattern = f"%{_like_escape(query)}%"
                query_filter = (
                    " AND (m.subject LIKE ? ESCAPE '\\'"
                    " OR m.from_addr LIKE ? ESCAPE '\\'"
                    " OR m.body LIKE ? ESCAPE '\\')"
                )
                query_params = [pattern, pattern, pattern]
            sql = (
                "SELECT m.uid, m.from_addr, m.subject, m.date_text "
                "FROM mail_cache m "
                "WHERE m.account = ? AND m.folder = ?"
                + query_filter
                + extra
                + " ORDER BY m.date_ts DESC, m.uid DESC LIMIT ?"
            )
            rows = index.execute(
                sql, [account_name, folder, *query_params, *params, limit]
            ).fetchall()
        return [
            {
                "uid": int(row[0]),
                "from": str(row[1] or ""),
                "subject": str(row[2] or ""),
                "date": str(row[3] or ""),
                "seen": False,
            }
            for row in rows
        ]
    finally:
        index.close()


def mail_search(
    params_or_query: Any = None,
    query: Any = None,
    from_addr: Any = None,
    subject: Any = None,
    since: Any = None,
    folder: Any = "INBOX",
    limit: Any = DEFAULT_SEARCH_LIMIT,
    account: Any = None,
) -> dict:
    """搜索邮件（先 IMAP SEARCH CHARSET UTF-8，失败退回本地 FTS5 索引）。

    支持注册表 ``mail_search({...})`` 与直接 ``mail_search("关键词", from_addr=...)``。
    返回：data = {"source": "imap"|"local", "query", "folder", "count", "messages"}。
    """
    if isinstance(params_or_query, dict):
        params = params_or_query
        query = params.get("query")
        from_addr = params.get("from_addr")
        subject = params.get("subject")
        since = params.get("since")
        folder = params.get("folder", "INBOX")
        limit = params.get("limit", DEFAULT_SEARCH_LIMIT)
        account = params.get("account", account)
    elif params_or_query is not None and query is None:
        query = params_or_query

    for name, value in (
        ("query", query),
        ("from_addr", from_addr),
        ("subject", subject),
    ):
        if value is not None and not isinstance(value, str):
            return fail(f"{name} 必须是字符串")
    if from_addr is not None:
        from_addr = from_addr.strip()
    if subject is not None:
        subject = subject.strip()
    query_text = query.strip() if isinstance(query, str) else ""

    if not query_text and not from_addr and not subject and not since:
        return fail("query 不能为空（或至少提供 from_addr/subject/since 之一）")

    since_imap: str | None = None
    since_ts: float | None = None
    if since is not None:
        if not isinstance(since, str):
            return fail("since 必须是 YYYY-MM-DD 格式的字符串")
        since_imap = _imap_since(since)
        if since_imap is None:
            return fail("since 格式不正确，应为 YYYY-MM-DD")
        try:
            since_ts = datetime.strptime(since.strip(), "%Y-%m-%d").timestamp()
        except ValueError:
            return fail("since 格式不正确，应为 YYYY-MM-DD")

    folder_name, folder_error = _normalize_folder(folder)
    if folder_error is not None or folder_name is None:
        return fail(folder_error or "folder 无效")

    bound = max(1, min(_coerce_int(limit, DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))

    account_dict, account_error = _resolve_account({"account": account})
    if account_error is not None:
        return account_error
    assert account_dict is not None
    account_name = str(account_dict.get("name") or "")

    criteria: list[str] = []
    if from_addr:
        criteria.append(f'FROM "{_escape_imap_string(from_addr)}"')
    if subject:
        criteria.append(f'SUBJECT "{_escape_imap_string(subject)}"')
    if since_imap:
        criteria.append(f"SINCE {since_imap}")
    if query_text:
        criteria.append(f'TEXT "{_escape_imap_string(query_text)}"')
    if not criteria:
        criteria.append("ALL")

    conn = None
    try:
        conn = _open_imap(account_dict)
        _imap_login(conn, account_dict)
        _open_inbox(conn, folder_name)

        imap_ok = False
        try:
            typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *criteria)
            imap_ok = typ == "OK"
        except Exception as exc:  # noqa: BLE001 - SEARCH 失败退回本地索引
            logger.info("IMAP SEARCH 异常（%s），退回本地索引", type(exc).__name__)
            imap_ok = False
            data = None

        if imap_ok:
            uids = _parse_uid_response(data)[:bound]
            messages: list[dict[str, Any]] = []
            for uid in uids:
                raw, flags = _fetch_raw(conn, uid)
                if not raw:
                    continue
                messages.append(_message_summary(raw, uid, seen=_SEEN_FLAG in flags))
            return ok(
                {
                    "source": "imap",
                    "query": query_text,
                    "folder": folder_name,
                    "count": len(messages),
                    "messages": messages,
                },
                f"IMAP 搜索到 {len(messages)} 封邮件",
            )

        messages = _local_search(
            conn,
            account_name,
            folder_name,
            query=query_text,
            from_addr=from_addr or "",
            subject=subject or "",
            since_ts=since_ts,
            limit=bound,
        )
        return ok(
            {
                "source": "local",
                "query": query_text,
                "folder": folder_name,
                "count": len(messages),
                "messages": messages,
            },
            f"本地索引搜索到 {len(messages)} 封邮件",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account_dict)
        return fail(
            f"搜索邮箱 {account_dict.get('name')} 失败：{reason}"
            "（请检查账号、授权码与网络）"
        )
    finally:
        if conn is not None:
            _close_imap(conn)


__all__ = [
    "MAIL_PROVIDER_PRESETS",
    "mail_accounts",
    "mail_list",
    "mail_list_folders",
    "mail_read",
    "mail_search",
    "mail_send",
    "mail_test",
    "LOCAL_FETCH_LIMIT",
    "MAIL_INDEX_FILENAME",
    "MAX_BODY_CHARS",
    "MAX_HEADER_CHARS",
    "MAX_LIST_LIMIT",
]
