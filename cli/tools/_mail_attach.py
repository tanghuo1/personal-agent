"""邮件附件保存与账号/连接测试（mail_tools 拆分）。"""
from __future__ import annotations

import hashlib
import logging
import unicodedata

from ._mail_base import (
    MAX_ATTACHMENT_BYTES,
    _coerce_int,
    _mail_not_configured_error,
    _config,
    _decode_header_value,
    _sanitize_error,
    email,
    fail,
    ok,
    re,
    validate_params,
)
from ._mail_core import (
    _close_imap,
    _fetch_raw,
    _imap_login,
    _message_attachments,
    _normalize_folder,
    _open_imap,
    _open_inbox,
    _resolve_account,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# R17：mail_save_attachment（写工作区，不打断对话）
# ---------------------------------------------------------------------------
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
    | {f"COM{index}" for index in "¹²³"}
    | {f"LPT{index}" for index in "¹²³"}
)
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_MAX_FILENAME_BYTES = 200
_MAX_EXTENSION_BYTES = 20


def _strip_format_chars(text: str) -> str:
    """去掉 Unicode 类别为 Cf 的字符（方向符、零宽字符、BOM、软连字符等）。"""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def _truncate_utf8_bytes(text: str, limit: int) -> str:
    """把 text 截到不超过 limit 个 UTF-8 字节，不切断多字节字符。"""
    if limit <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _sanitize_attachment_filename(name: str) -> str:
    """清洗附件文件名：去目录部分、Cf 字符与 ..、替换非法字符、规避 Windows 保留名、按 UTF-8 字节截断。"""
    text = _strip_format_chars(str(name or "")).strip()
    if text:
        # 无论 / 还是 \ 都只保留最后一段，去掉目录分隔符与路径穿越。
        text = re.split(r"[\\/]", text)[-1]
    text = text.replace("..", "_")
    text = _INVALID_FILENAME_CHARS.sub("_", text)
    text = text.strip().rstrip(". ")
    if not text or text in {".", ".."}:
        text = "attachment"
    # B5：主名先去掉尾随空格和点再判保留名（Windows 会忽略 "con .txt" 里的空格）。
    stem = text.split(".", 1)[0].rstrip(" .").upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        text = "_" + text
    if len(text.encode("utf-8")) > _MAX_FILENAME_BYTES:
        root, dot, ext = text.rpartition(".")
        root_budget = _MAX_FILENAME_BYTES - len(ext.encode("utf-8")) - 1
        if dot and len(ext.encode("utf-8")) <= _MAX_EXTENSION_BYTES and root_budget > 0:
            text = (
                _truncate_utf8_bytes(root, root_budget).rstrip(" .")
                + "."
                + ext
            )
        else:
            text = _truncate_utf8_bytes(text, _MAX_FILENAME_BYTES)
        text = text.rstrip(" .")
        if not text or text in {".", ".."}:
            text = "attachment"
    return text


def _find_attachment_part(
    message: email.message.Message, filename: str
) -> email.message.Message | None:
    """按解码后的文件名找到对应 MIME 部件；找不到返回 None。"""
    for part in message.walk():
        if part.is_multipart():
            continue
        disposition = (part.get("Content-Disposition") or "").lower()
        raw_filename = part.get_filename()
        decoded = _decode_header_value(raw_filename) if raw_filename else ""
        content_type = (part.get_content_type() or "").lower()
        is_calendar = content_type == "text/calendar"
        if "attachment" not in disposition and not decoded and not is_calendar:
            continue
        if decoded == filename:
            return part
    return None


def _attachment_payload(part: email.message.Message) -> bytes:
    """取出附件原始字节；解码失败时按 utf-8 编码文本兜底。"""
    payload = part.get_payload(decode=True)
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    raw = part.get_payload()
    if isinstance(raw, str):
        return raw.encode("utf-8")
    return b""


def _resolve_save_dest(
    value: Any,
) -> tuple[Path | None, Path | None, str | None]:
    """解析保存目录：必须在真实工作区内（全盘模式也不放行）。"""
    if not isinstance(value, str) or not value.strip():
        return None, None, "dest 必须是非空路径字符串"
    from .file_tools import _resolve_in_root, _workspace_root
    from .path_safety import canonical

    workspace_base = (
        _config.workspace_base()
        if _config.workspace_unrestricted()
        else _workspace_root()
    )
    canonical_base = canonical(workspace_base)
    target, resolution_error = _resolve_in_root(value)
    if resolution_error is not None or target is None:
        return None, None, (
            f"保存目录不允许（仅限工作区内路径）：{resolution_error or value}"
        )
    try:
        inside = canonical(target).is_relative_to(canonical_base)
    except (OSError, RuntimeError):
        inside = False
    if not inside:
        return None, None, f"保存目录不允许（仅限工作区内路径）：{value}"
    if target.exists() and not target.is_dir():
        return None, None, f"dest 已存在且不是目录：{value}"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, None, f"创建保存目录失败：{value}（{exc}）"
    try:
        if not canonical(target).is_relative_to(canonical_base):
            return None, None, f"保存目录不允许（仅限工作区内路径）：{value}"
    except (OSError, RuntimeError):
        return None, None, f"保存目录不允许（仅限工作区内路径）：{value}"
    return target, canonical_base, None


def _numbered_attachment_name(name: str, index: int) -> str:
    """同名文件已存在时的候选名：``name (index).ext``（无扩展名则不加点）。"""
    root, dot, ext = name.rpartition(".")
    if dot and root:
        stem, suffix = root, dot + ext
    else:
        stem, suffix = name, ""
    return f"{stem} ({index}){suffix}"


def mail_save_attachment(params: dict) -> dict:
    """把指定 uid 邮件里的某个附件保存到工作区内目录（只写工作区）。

    参数：params = {"account": str | None, "uid": int, "filename": str,
          "dest": str, "folder": str（可选，默认 INBOX）}；
          filename 为 mail_read 返回的附件名，dest 为工作区内的目标目录。
    返回：成功时 data = {"account", "folder", "uid", "filename", "path",
          "absolute_path", "bytes"}；文件名会清洗路径分隔符、.. 与 Windows
          保留名；dest 超出工作区一律拒绝。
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
    filename = checked.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        return fail("filename 必须是非空字符串")
    filename = filename.strip()
    folder, folder_error = _normalize_folder(checked.get("folder"))
    if folder_error is not None or folder is None:
        return fail(folder_error or "folder 无效")

    dest_dir, canonical_base, dest_error = _resolve_save_dest(checked.get("dest"))
    if dest_error is not None or dest_dir is None:
        return fail(dest_error or "dest 无效")

    data: bytes | None = None
    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn, folder)
        raw, _flags = _fetch_raw(conn, uid)
        if not raw:
            return fail(f"未找到 uid={uid} 的邮件")
        message = email.message_from_bytes(raw)
        part = _find_attachment_part(message, filename)
        if part is None:
            available = [
                item["filename"]
                for item in _message_attachments(message)
                if item.get("filename")
            ]
            listed = "、".join(available) if available else "无"
            return fail(f"未找到附件 {filename!r}；该邮件附件：{listed}")
        data = _attachment_payload(part)
    except Exception as exc:  # noqa: BLE001 - 网络/认证失败统一转可读错误
        reason = _sanitize_error(exc, account)
        return fail(f"读取邮箱 {account.get('name')} 失败：{reason}（请检查账号、授权码与网络）")
    finally:
        if conn is not None:
            _close_imap(conn)

    if len(data) > MAX_ATTACHMENT_BYTES:
        return fail(
            f"附件超过单个 {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB 限制"
        )

    from .file_tools import _relative, _verify_write_parent, _workspace_root
    from .path_safety import canonical, is_link_like, workspace_base_path

    base_name = _sanitize_attachment_filename(filename)
    base_target = dest_dir / base_name
    if is_link_like(base_target):
        return fail(f"目标文件是符号链接或联接点，拒绝写入：{base_name}")
    parent_error = _verify_write_parent(base_target)
    if parent_error is not None:
        return fail(parent_error)
    try:
        inside = canonical(base_target).is_relative_to(canonical_base)
    except (OSError, RuntimeError):
        inside = False
    if not inside:
        return fail(f"保存路径不允许（仅限工作区内路径）：{base_name}")

    # A3：目标已存在时不覆盖，自动改名为 name (1).ext、name (2).ext……
    # 用独占创建（"xb"）落盘，避免检查与写入之间被替换成符号链接或并发覆盖。
    saved_name = base_name
    target = base_target
    index = 1
    while True:
        if not target.exists() and not is_link_like(target):
            try:
                with open(target, "xb") as handle:
                    handle.write(data)
                break
            except FileExistsError:
                pass
            except OSError as exc:
                return fail(f"保存附件失败：{saved_name}（{exc}）")
        if index > 10000:
            return fail(f"保存附件失败：同名文件过多（{base_name}）")
        saved_name = _numbered_attachment_name(base_name, index)
        target = dest_dir / saved_name
        index += 1

    # A4：登记附件为外部来源文件，读取时标不可信（来源先规范化，去掉附件名）。
    try:
        from .external_files import normalize_source, record_external_file

        record_external_file(
            target,
            sha256=hashlib.sha256(data).hexdigest(),
            source=normalize_source(
                f"mail:{account['name']}/{folder}/uid={uid}/{saved_name}"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 登记失败不影响保存结果
        logger.warning("登记邮件附件为外部来源失败（已忽略）：%s", exc)

    response = ok(
        {
            "account": account["name"],
            "folder": folder,
            "uid": uid,
            "filename": saved_name,
            "path": _relative(target),
            "absolute_path": str(target),
            "bytes": len(data),
        },
        f"附件已保存到 {_relative(target)}",
    )
    try:
        from agent import file_history as _file_history

        record = _file_history.record_change(
            target,
            before=None,
            after=data,
            existed_before=False,
            workspace_root=workspace_base_path(_workspace_root()),
        )
        if isinstance(record, dict):
            _file_history.attach_history_notices(response, [record])
    except Exception:  # noqa: BLE001 - 历史记录失败不影响保存结果
        pass
    return response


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
        return _mail_not_configured_error()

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
