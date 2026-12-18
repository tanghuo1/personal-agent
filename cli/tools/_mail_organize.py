"""邮件标记/移动/归档（mail_tools 拆分）。"""
from __future__ import annotations

from ._mail_base import (
    ARCHIVE_FOLDER,
    _coerce_int,
    _sanitize_error,
    encode_utf7,
    fail,
    ok,
    validate_params,
)
from ._mail_core import (
    _close_imap,
    _imap_login,
    _normalize_folder,
    _open_imap,
    _open_inbox,
    _resolve_account,
)
from ._mail_folders import _parse_list_entry


# ---------------------------------------------------------------------------
# M4：邮件整理（mutating，需确认）
# ---------------------------------------------------------------------------
_MARK_FLAGS: dict[str, tuple[str, str]] = {
    "read": ("+FLAGS", "\\Seen"),
    "unread": ("-FLAGS", "\\Seen"),
    "flagged": ("+FLAGS", "\\Flagged"),
    "unflagged": ("-FLAGS", "\\Flagged"),
}


def _normalize_positive_uid(value: Any) -> tuple[int | None, str | None]:
    uid = _coerce_int(value, -1)
    if uid <= 0:
        return None, "uid 必须是正整数"
    return uid, None


def _move_selected_uid(conn: Any, uid: int, target_folder: str) -> None:
    """当前已选中源文件夹：COPY 到目标后原处打 \\Deleted 并 EXPUNGE。"""
    encoded_target = encode_utf7(target_folder)
    typ, _ = conn.uid("COPY", str(uid), encoded_target)
    if typ != "OK":
        raise RuntimeError(f"IMAP COPY 到 {target_folder} 失败（{typ}）")
    typ, _ = conn.uid("STORE", str(uid), "+FLAGS", "(\\Deleted)")
    if typ != "OK":
        raise RuntimeError(f"IMAP 标记删除失败（{typ}）")
    typ, _ = conn.expunge()
    if typ != "OK":
        raise RuntimeError(f"IMAP EXPUNGE 失败（{typ}）")


def _ensure_folder_exists(conn: Any, folder: str) -> None:
    """确保目标文件夹存在；不存在时 IMAP CREATE。"""
    typ, data = conn.list()
    if typ != "OK":
        raise RuntimeError(f"IMAP LIST 失败（{typ}）")
    names: list[str] = []
    for item in data or []:
        parsed = _parse_list_entry(item)
        if parsed is not None:
            names.append(str(parsed.get("name") or ""))
    target = folder.strip().lower()
    if target in {name.strip().lower() for name in names if name.strip()}:
        return
    typ, _ = conn.create(encode_utf7(folder))
    if typ != "OK":
        raise RuntimeError(f"创建文件夹 {folder} 失败（{typ}）")


def mail_mark(params: dict) -> dict:
    """标记邮件：flag ∈ read|unread|flagged|unflagged（IMAP STORE ±FLAGS）。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    uid, uid_error = _normalize_positive_uid(checked.get("uid"))
    if uid_error is not None or uid is None:
        return fail(uid_error or "uid 无效")
    raw_flag = checked.get("flag")
    if not isinstance(raw_flag, str):
        return fail("flag 必须是 read|unread|flagged|unflagged")
    flag = raw_flag.strip().lower()
    if flag not in _MARK_FLAGS:
        return fail("flag 必须是 read|unread|flagged|unflagged")
    folder, folder_error = _normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        return fail(folder_error or "folder 无效")
    operation, imap_flag = _MARK_FLAGS[flag]

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn, folder, readonly=False)
        typ, _ = conn.uid("STORE", str(uid), operation, f"({imap_flag})")
        if typ != "OK":
            raise RuntimeError(f"IMAP STORE 失败（{typ}）")
        return ok(
            {"account": account["name"], "folder": folder, "uid": uid, "flag": flag},
            f"已标记邮件 uid={uid} 为 {flag}",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(
            f"标记邮件 {uid} 失败：{reason}（请检查账号、授权码与网络）"
        )
    finally:
        if conn is not None:
            _close_imap(conn)


def mail_move(params: dict) -> dict:
    """把邮件从 INBOX 移动到目标 folder（IMAP COPY + \\Deleted + EXPUNGE）。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    uid, uid_error = _normalize_positive_uid(checked.get("uid"))
    if uid_error is not None or uid is None:
        return fail(uid_error or "uid 无效")
    raw_folder = checked.get("folder")
    if not isinstance(raw_folder, str) or not raw_folder.strip():
        return fail("folder 必须是非空字符串")
    target_folder = raw_folder.strip()

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn, "INBOX", readonly=False)
        _move_selected_uid(conn, uid, target_folder)
        return ok(
            {"account": account["name"], "uid": uid, "folder": target_folder},
            f"已移动邮件 uid={uid} 到 {target_folder}",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(
            f"移动邮件 {uid} 失败：{reason}（请检查账号、授权码与网络）"
        )
    finally:
        if conn is not None:
            _close_imap(conn)


def mail_archive(params: dict) -> dict:
    """把 INBOX 中的邮件归档到 Archive 文件夹（不存在时先 CREATE）。"""
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    uid, uid_error = _normalize_positive_uid(checked.get("uid"))
    if uid_error is not None or uid is None:
        return fail(uid_error or "uid 无效")

    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _ensure_folder_exists(conn, ARCHIVE_FOLDER)
        _open_inbox(conn, "INBOX", readonly=False)
        _move_selected_uid(conn, uid, ARCHIVE_FOLDER)
        return ok(
            {"account": account["name"], "uid": uid, "folder": ARCHIVE_FOLDER},
            f"已归档邮件 uid={uid} 到 {ARCHIVE_FOLDER}",
        )
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return fail(
            f"归档邮件 {uid} 失败：{reason}（请检查账号、授权码与网络）"
        )
    finally:
        if conn is not None:
            _close_imap(conn)
