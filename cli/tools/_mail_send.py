"""受控发信与队列发送（mail_tools 拆分）。"""
from __future__ import annotations

from ._mail_base import (
    EmailMessage,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENT_TOTAL_BYTES,
    _account_password,
    _coerce_int,
    _config,
    _decode_header_value,
    _html_to_text,
    _sanitize_error,
    contact_tools,
    email,
    fail,
    formatdate,
    logger,
    make_msgid,
    mimetypes,
    ok,
    re,
    record_sent,
    validate_params,
)
from ._mail_core import (
    _close_imap,
    _close_smtp,
    _fetch_raw,
    _imap_login,
    _open_imap,
    _open_inbox,
    _open_smtp,
    _resolve_account,
)


# ---------------------------------------------------------------------------
# 工具 3：mail_send（mutating，需确认）
# ---------------------------------------------------------------------------
def _resolve_recipients(
    value: Any,
) -> tuple[list[str], list[tuple[str, str]], dict | None]:
    """解析收件人：支持邮箱地址、``名字 <邮箱>``，以及按联系人名字解析。

    返回：(邮箱列表, [(联系人显示名, 邮箱)], 失败结果或 None)。
    """
    if isinstance(value, str):
        candidates = [item.strip() for item in value.split(",")]
    elif isinstance(value, list):
        candidates = [str(item).strip() for item in value]
    else:
        return [], [], fail("to 必须是逗号分隔的邮箱地址字符串")

    entries = [item for item in candidates if item]
    if not entries:
        return [], [], fail("收件人 to 不能为空")

    recipients: list[str] = []
    contacts: list[tuple[str, str]] = []
    for entry in entries:
        if "@" in entry:
            parsed = email.utils.getaddresses([entry])
            if len(parsed) != 1:
                return [], [], fail(f"收件人地址格式不正确：{entry}")
            display_name, address = parsed[0]
            address = address.strip()
            local, sep, domain = address.rpartition("@")
            if (
                not sep
                or not local
                or not domain
                or any(ch.isspace() for ch in address)
            ):
                return [], [], fail(f"收件人地址格式不正确：{entry}")
            recipients.append(address)
            contacts.append((str(display_name or "").strip(), address))
            continue

        # M8：不含 @ 视为联系人名字，先查 contacts 表。
        candidates_found = contact_tools.lookup_contacts(entry)
        if not candidates_found:
            return [], [], fail(
                f"收件人地址格式不正确或未找到联系人：{entry}",
                {"reason": "contact_not_found", "candidates": []},
            )
        lowered = entry.strip().lower()
        exact = [
            item
            for item in candidates_found
            if str(item.get("name") or "").strip().lower() == lowered
        ]
        if len(exact) == 1:
            chosen = exact[0]
        elif len(exact) > 1:
            candidates_found = exact
            chosen = None
        elif len(candidates_found) == 1:
            chosen = candidates_found[0]
        else:
            chosen = None
        if chosen is None:
            described = "；".join(
                f"{item.get('name') or item.get('email')} <{item.get('email')}>"
                for item in candidates_found[:10]
            )
            return [], [], fail(
                f"联系人「{entry}」有多个匹配，请让用户从候选中选择：{described}",
                {
                    "reason": "ambiguous_contact",
                    "needs_contact_choice": True,
                    "candidates": candidates_found,
                },
            )
        address = str(chosen.get("email") or "").strip()
        display_name = str(chosen.get("name") or entry).strip()
        recipients.append(address)
        contacts.append((display_name, address))
    return recipients, contacts, None


_REPLY_SUBJECT_RE = re.compile(r"^\s*re\s*:", re.IGNORECASE)


def _reply_subject(subject: str, original_subject: str) -> str:
    """回复邮件的主题：原主题已有 Re: 前缀则原样，否则补「Re: 」。"""
    if subject.strip() or not original_subject:
        return subject
    if _REPLY_SUBJECT_RE.match(original_subject):
        return original_subject
    return f"Re: {original_subject}"


def _validate_reply_uid(value: Any) -> tuple[int | None, str | None]:
    """校验 reply_to_uid；未提供返回 (None, None)。"""
    if value is None:
        return None, None
    uid = _coerce_int(value, -1)
    if uid <= 0:
        return None, "reply_to_uid 必须是正整数"
    return uid, None


def _load_reply_source(account: dict[str, Any], uid: int) -> tuple[dict[str, str] | None, dict | None]:
    """从 INBOX 取原邮件，返回发件人、Subject 与 Message-ID。"""
    conn = None
    try:
        conn = _open_imap(account)
        _imap_login(conn, account)
        _open_inbox(conn)
        raw, _flags = _fetch_raw(conn, uid)
        if not raw:
            return None, fail(f"未找到 uid={uid} 的原邮件")
        original = email.message_from_bytes(raw)
        return {
            "from": _decode_header_value(original.get("From")),
            "subject": _decode_header_value(original.get("Subject")),
            "message_id": str(original.get("Message-ID") or "").strip(),
        }, None
    except Exception as exc:  # noqa: BLE001 - 读取原邮件失败转可读错误
        reason = _sanitize_error(exc, account)
        return None, fail(f"读取原邮件失败：{reason}")
    finally:
        if conn is not None:
            _close_imap(conn)


def _prepare_attachments(
    value: Any,
) -> tuple[list[tuple[str, bytes]] | None, dict | None]:
    """校验并读取附件：仅限工作区内文件，单个 ≤20MB、总计 ≤25MB。"""
    if value is None:
        return [], None
    if not isinstance(value, list):
        return None, fail("attachments 必须是路径列表")
    from .file_tools import _resolve_in_root, _workspace_root
    from .path_safety import canonical

    # R4：附件始终限定在真实工作区内。全盘模式下 _resolve_in_root 会放行
    # 任意绝对路径，因此这里另外按真实工作区（workspace_base，不看开关）
    # 做 canonical containment 判定，工作区外一律拒绝。
    workspace_base = (
        _config.workspace_base()
        if _config.workspace_unrestricted()
        else _workspace_root()
    )
    canonical_base = canonical(workspace_base)

    prepared: list[tuple[str, bytes]] = []
    total = 0
    for raw_path in value:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None, fail("attachments 的每一项必须是非空路径字符串")
        target, resolution_error = _resolve_in_root(raw_path)
        if resolution_error is not None or target is None:
            return None, fail(
                f"附件路径不允许（仅限工作区内文件）：{resolution_error or raw_path}"
            )
        try:
            inside_workspace = canonical(target).is_relative_to(canonical_base)
        except (OSError, RuntimeError):
            inside_workspace = False
        if not inside_workspace:
            return None, fail(
                f"附件路径不允许（仅限工作区内文件）：{raw_path}；"
                "请先把文件复制到工作区再发送"
            )
        if not target.is_file():
            return None, fail(f"附件不存在或不是文件：{raw_path}")
        try:
            size = target.stat().st_size
        except OSError as exc:
            return None, fail(f"读取附件失败：{raw_path}（{exc}）")
        if size > MAX_ATTACHMENT_BYTES:
            return None, fail(
                f"附件 {target.name} 超过单个 {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB 限制"
            )
        if total + size > MAX_ATTACHMENT_TOTAL_BYTES:
            return None, fail(
                f"附件总大小超过 {MAX_ATTACHMENT_TOTAL_BYTES // (1024 * 1024)}MB 限制"
            )
        try:
            data = target.read_bytes()
        except OSError as exc:
            return None, fail(f"读取附件失败：{raw_path}（{exc}）")
        total += len(data)
        if len(data) > MAX_ATTACHMENT_BYTES:
            return None, fail(
                f"附件 {target.name} 超过单个 {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB 限制"
            )
        if total > MAX_ATTACHMENT_TOTAL_BYTES:
            return None, fail(
                f"附件总大小超过 {MAX_ATTACHMENT_TOTAL_BYTES // (1024 * 1024)}MB 限制"
            )
        prepared.append((target.name, data))
    return prepared, None


AUTO_MAIL_MIN_DELAY_SECONDS = 30.0


def _format_delay_seconds(value: float) -> str:
    """延迟秒数的展示文本：整数不带 .0，小数保留有效位。"""
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:g}"


def _find_account_by_name(name: str) -> dict[str, Any] | None:
    accounts = _config.get_mail_accounts()
    if not accounts:
        return None
    wanted = str(name or "").strip()
    if wanted:
        for account in accounts:
            if str(account.get("name") or "").strip() == wanted:
                return account
        return None
    return accounts[0]


def send_queued_message(account_name: str, message_bytes: bytes) -> dict[str, Any]:
    """把队列里已构造好的 MIME 邮件通过 SMTP 发出（F12 延迟发送用）。

    只返回内部结果（不向模型暴露）；密码绝不写日志或返回值。
    """
    if not isinstance(message_bytes, (bytes, bytearray)) or not message_bytes:
        return {"ok": False, "message": "队列中的邮件内容为空"}
    account = _find_account_by_name(account_name)
    if account is None:
        label = str(account_name or "").strip() or "默认"
        return {
            "ok": False,
            "message": f"邮箱账号 {label} 不存在或已删除，无法发送延迟邮件",
        }
    password = _account_password(account)
    if not password:
        return {"ok": False, "message": f"邮箱账号 {account.get('name')} 未配置密码"}
    user = str(account.get("user") or "")
    import email.policy

    message = email.message_from_bytes(bytes(message_bytes), policy=email.policy.default)
    server = None
    try:
        server = _open_smtp(account)
        server.login(user, password)
        server.send_message(message)
    except Exception as exc:  # noqa: BLE001
        reason = _sanitize_error(exc, account)
        return {
            "ok": False,
            "message": f"发送邮件失败：{reason}（请检查账号、授权码与网络）",
        }
    finally:
        if server is not None:
            _close_smtp(server)
    return {"ok": True, "data": {"message_id": str(message.get("Message-ID") or "")}}


def mail_send(params: dict) -> dict:
    """发送一封邮件（SMTP_SSL / STARTTLS，UTF-8 编码）。

    参数：params = {"account": str | None, "to": str, "subject": str,
          "body": str, "reply_to_uid": int（可选）, "attachments": [path]（可选）,
          "html_body": str（可选）}；to 支持逗号分隔多个地址。
    - ``reply_to_uid`` 给出时从原邮件取 Message-ID 自动带 In-Reply-To /
      References，并给主题加 ``Re: `` 前缀（已有则不重复）；
    - ``attachments`` 仅允许工作区内文件，单个 ≤20MB、总计 ≤25MB；
    - ``html_body`` 给出时同时生成纯文本版本（HTMLParser 去标签），
      构造 multipart/alternative。
    返回：成功时 data = {"message_id", "to": [...]}；失败时为可读错误。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    account, account_error = _resolve_account(checked)
    if account_error is not None:
        return account_error
    assert account is not None

    recipients, recipient_contacts, recipient_error_result = _resolve_recipients(
        checked.get("to")
    )
    if recipient_error_result is not None:
        return recipient_error_result

    subject = checked.get("subject", "")
    if not isinstance(subject, str):
        return fail("subject 必须是字符串")
    body = checked.get("body", "")
    if not isinstance(body, str):
        return fail("body 必须是字符串")
    html_body = checked.get("html_body")
    if html_body is not None and not isinstance(html_body, str):
        return fail("html_body 必须是字符串")

    reply_uid, reply_error = _validate_reply_uid(checked.get("reply_to_uid"))
    if reply_error is not None:
        return fail(reply_error)

    attachments, attachment_error = _prepare_attachments(checked.get("attachments"))
    if attachment_error is not None or attachments is None:
        return attachment_error or fail("附件无效")

    password = _account_password(account)
    if not password:
        return fail(f"邮箱账号 {account.get('name')} 未配置密码")

    in_reply_to = ""
    if reply_uid is not None:
        original, reply_load_error = _load_reply_source(account, reply_uid)
        if reply_load_error is not None or original is None:
            return reply_load_error or fail("读取原邮件失败")
        # A1：待批准执行时主题已在停放时定死并写进 params，这里读原信只为
        # 取 Message-ID；只有实时/直接执行才按原信主题自动补 Re:。
        parked_execution = False
        try:
            from . import registry as registry_module

            parked_execution = bool(registry_module.is_parked_execution())
        except Exception:  # noqa: BLE001 - 上下文不可用按非待批准执行处理
            parked_execution = False
        if not parked_execution:
            original_subject = original.get("subject") or ""
            subject = _reply_subject(subject, original_subject)
        in_reply_to = original.get("message_id") or ""

    user = str(account.get("user") or "")
    message = EmailMessage()
    message["From"] = user
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    domain = user.rpartition("@")[2]
    message_id = make_msgid(domain=domain) if domain else make_msgid()
    message["Message-ID"] = message_id
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = in_reply_to

    if html_body is not None:
        plain_text = body if body.strip() else _html_to_text(html_body)
        message.set_content(plain_text, charset="utf-8")
        message.add_alternative(html_body, subtype="html", charset="utf-8")
    else:
        message.set_content(body, charset="utf-8")

    for filename, data in attachments:
        content_type, _encoding = mimetypes.guess_type(filename)
        maintype, _, subtype = (content_type or "application/octet-stream").partition("/")
        message.add_attachment(
            data,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=filename,
        )

    # F12/C2：延迟发送窗口。>0 时审批通过后不立即发，进入 daemon 发送队列并通知。
    configured_delay = _config.get_mail_send_delay_seconds()
    try:
        from . import registry as registry_module

        session_id, turn_id = registry_module.current_action_context()
        approved = bool(registry_module.is_tool_call_approved("mail_send"))
    except Exception:  # noqa: BLE001 - 上下文不可用时按无会话、未批准处理
        session_id, turn_id, approved = None, None, False
    approved_by = "user" if approved else ""

    try:
        from daemon import runtime_state as daemon_runtime_state

        queue_processor_active = bool(
            daemon_runtime_state.is_mail_queue_runtime_active()
        )
    except Exception:  # noqa: BLE001 - 状态不可用按无队列处理
        queue_processor_active = False

    try:
        permission_mode = str(_config.get_permission_mode()).strip().lower()
    except Exception:  # noqa: BLE001
        permission_mode = ""

    delay_seconds = configured_delay
    cli_no_retract_notice = False
    if not queue_processor_active:
        if approved or permission_mode == "auto":
            # 纯 CLI 没有进程处理发送队列：确认后（或 auto 裸调用）直接发送，
            # 不入队。未批准的 ask 裸 handler 调用（不经过权限闸门的旧脚本/
            # 测试）保持原入队行为；真实 CLI 的确认流程总会进入批准作用域。
            delay_seconds = 0.0
            cli_no_retract_notice = configured_delay > 0
    elif (
        permission_mode == "auto"
        and not approved
        and delay_seconds < AUTO_MAIL_MIN_DELAY_SECONDS
    ):
        # C2：auto 模式未经用户卡片批准时，至少留 30 秒撤回窗口。
        delay_seconds = AUTO_MAIL_MIN_DELAY_SECONDS

    if delay_seconds > 0:
        from daemon import actions as actions_store
        from daemon import mail_queue as mail_queue_store
        from daemon import notifications as notifications_store

        delay_text = _format_delay_seconds(delay_seconds)
        to_text = ", ".join(recipients)
        summary, target = actions_store.build_action_summary(
            "mail_send", checked, {"ok": True}, ["send_external"]
        )
        queued = mail_queue_store.enqueue(
            str(account.get("name") or ""),
            recipients,
            message.as_bytes(),
            message_id=message_id,
            reply_to_uid=reply_uid,
            attachments=[filename for filename, _ in attachments],
            recipient_contacts=list(recipient_contacts),
            session_id=session_id,
            turn_id=turn_id,
            approved_by=approved_by,
            summary=summary,
            target=target,
            delay_seconds=delay_seconds,
        )
        queue_id = str(queued["id"])
        try:
            notice = notifications_store.add_notification(
                "邮件已进入发送队列",
                f"{delay_text} 秒后发出给 {to_text}，可撤回",
                "mail",
                session_id,
                action_label="撤回",
                action_ref=queue_id,
            )
            if isinstance(notice, dict) and notice.get("id"):
                mail_queue_store.set_notification(queue_id, str(notice["id"]))
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响入队
            logger.warning("写入延迟发信通知失败：%s", exc)
        queued_data: dict[str, Any] = {
            "message_id": message_id,
            "to": recipients,
            "queued": True,
            "queue_id": queue_id,
            "send_at": queued["send_at"],
            "delay_seconds": (
                int(delay_seconds)
                if float(delay_seconds).is_integer()
                else delay_seconds
            ),
        }
        if reply_uid is not None:
            queued_data["reply_to_uid"] = reply_uid
        if attachments:
            queued_data["attachments"] = [filename for filename, _ in attachments]
        return ok(
            queued_data,
            f"邮件已进入发送队列：{delay_text} 秒后发出给 {to_text}，可撤回",
        )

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
    try:
        for display_name, address in recipient_contacts:
            if display_name:
                contact_tools.set_contact_name(address, display_name)
    except Exception as exc:  # noqa: BLE001 - 联系人名字更新失败不影响发送
        logger.warning("更新联系人名字失败：%s", exc)
    data: dict[str, Any] = {"message_id": message_id, "to": recipients}
    if reply_uid is not None:
        data["reply_to_uid"] = reply_uid
    if attachments:
        data["attachments"] = [filename for filename, _ in attachments]
    sent_message = f"邮件已发送到 {len(recipients)} 个收件人"
    if cli_no_retract_notice:
        sent_message += "（CLI 不支持撤回窗口，已直接发送）"
    return ok(data, sent_message)
