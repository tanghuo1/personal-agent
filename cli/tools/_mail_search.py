"""邮件搜索与本地索引（mail_tools 拆分）。"""
from __future__ import annotations

from ._mail_base import (
    MAX_HEADER_CHARS,
    _SEEN_FLAG,
    _coerce_int,
    _decode_header_value,
    _extract_body_text,
    _sanitize_error,
    _truncate,
    datetime,
    email,
    fail,
    logger,
    ok,
    sqlite3,
    time,
)
from ._mail_core import (
    _close_imap,
    _fetch_raw,
    _imap_login,
    _imap_since,
    _normalize_folder,
    _open_imap,
    _open_inbox,
    _resolve_account,
)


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
