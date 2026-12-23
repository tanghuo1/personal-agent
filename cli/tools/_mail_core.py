"""邮箱 IMAP/SMTP 连接与列信/读信（mail_tools 拆分）。"""
from __future__ import annotations

from ._mail_base import (
    DEFAULT_LIST_LIMIT,
    MAX_BODY_CHARS,
    MAX_HEADER_CHARS,
    MAX_LIST_LIMIT,
    _FLAGS_PATTERN,
    _IMAP_MONTHS,
    _SEEN_FLAG,
    _UID_PATTERN,
    _account_password,
    _coerce_int,
    _mail_not_configured_error,
    _config,
    _decode_header_value,
    _extract_body_text,
    _sanitize_error,
    _truncate,
    contact_tools,
    contextlib,
    datetime,
    email,
    encode_utf7,
    fail,
    imaplib,
    logger,
    ok,
    smtplib,
    validate_params,
)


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
        return None, _mail_not_configured_error()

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


def _open_inbox(conn: Any, folder: str = "INBOX", *, readonly: bool = True) -> None:
    """选择指定文件夹（默认 INBOX；默认只读，不改变任何邮件标志）。

    ``folder`` 是 Unicode 名称，发往服务器前做 IMAP modified UTF-7 编码。
    """
    mailbox = encode_utf7(folder)
    typ, _ = conn.select(mailbox, readonly=readonly)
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
            try:
                contact_tools.record_message_contacts(message)
            except Exception as exc:  # noqa: BLE001 - 联系人收集失败不影响列信
                logger.warning("收集邮件联系人失败（uid=%s）：%s", uid, exc)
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


def _message_attachments(message: email.message.Message) -> list[dict[str, Any]]:
    """提取附件元信息（文件名 / mimeType / 大小）；text/calendar 也标出。"""
    attachments: list[dict[str, Any]] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        raw_filename = part.get_filename()
        filename = _decode_header_value(raw_filename) if raw_filename else ""
        content_type = (part.get_content_type() or "").lower()
        is_calendar = content_type == "text/calendar"
        if "attachment" not in disposition and not filename and not is_calendar:
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)):
            size = len(payload)
        else:
            raw = part.get_payload()
            size = len(str(raw or ""))
        attachments.append(
            {"filename": filename, "mimeType": content_type, "size": size}
        )
    return attachments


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
                "attachments": _message_attachments(message),
            },
            f"已读取邮件 uid={uid}",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(f"读取邮箱 {account.get('name')} 失败：{reason}（请检查账号、授权码与网络）")
    finally:
        if conn is not None:
            _close_imap(conn)
