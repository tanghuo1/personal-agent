"""邮箱文件夹列举（mail_tools 拆分）。"""
from __future__ import annotations

from ._mail_base import (
    _sanitize_error,
    decode_utf7,
    fail,
    ok,
    re,
    validate_params,
)
from ._mail_core import (
    _close_imap,
    _imap_login,
    _open_imap,
    _resolve_account,
)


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
