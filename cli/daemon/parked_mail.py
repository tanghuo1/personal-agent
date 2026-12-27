"""A1：待批准邮件预览的停放前解析与旧预览失效恢复。

从 ``parked.py`` 拆出，避免主模块超过 F9 行数上限；对外的常量和函数
由 ``parked.py`` 重新导出，调用方仍从 ``daemon.parked`` 取用。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from tools.approval_previews import MAIL_PREVIEW_VERSION

logger = logging.getLogger("daemon.parked")

PREVIEW_UPDATED_RESULT = "预览规则已更新，请让助手重新发起"

# A1：停放参数白名单（params 里只放 schema 允许的键；confirm 会被执行前剥离）。
MAIL_SEND_PARK_KEYS: frozenset[str] = frozenset(
    {
        "account",
        "to",
        "subject",
        "body",
        "html_body",
        "reply_to_uid",
        "attachments",
        "confirm",
    }
)
CALENDAR_ADD_PARK_KEYS: frozenset[str] = frozenset(
    {"title", "start", "end", "all_day", "location", "note", "rrule", "confirm"}
)
CALENDAR_ACCEPT_PARK_KEYS: frozenset[str] = frozenset(
    {"account", "uid", "folder", "confirm"}
)
PARK_PARAM_WHITELISTS: dict[str, frozenset[str]] = {
    "mail_send": MAIL_SEND_PARK_KEYS,
    "calendar_add": CALENDAR_ADD_PARK_KEYS,
    "calendar_accept_invite": CALENDAR_ACCEPT_PARK_KEYS,
}


def fail_outdated_mail_previews(path: Path) -> list[dict[str, Any]]:
    """把旧预览（version 不等于当前常量）的 mail_send pending 行标为 failed。

    修改旧行前按规则 16 调用 daemon.backups 的备份逻辑；幂等，重复调用
    不会重复改行。
    """
    from . import parked as parked_store

    with parked_store._SCHEMA_LOCK, parked_store._connection(path) as connection:
        rows = connection.execute(
            "SELECT * FROM parked_actions WHERE tool = ? AND status = ?",
            ("mail_send", parked_store.STATUS_PENDING),
        ).fetchall()
        candidates: list[dict[str, Any]] = []
        for raw in rows:
            full = parked_store._full_row(raw)
            if full is None:
                continue
            preview = full.get("preview") or {}
            if preview.get("version") == MAIL_PREVIEW_VERSION:
                continue
            candidates.append(full)
        if not candidates:
            return []
        parked_store._backup_before_migration(path)
        outdated: list[dict[str, Any]] = []
        for full in candidates:
            cursor = connection.execute(
                "UPDATE parked_actions SET status = ?, result = ? "
                "WHERE id = ? AND status = ?",
                (
                    parked_store.STATUS_FAILED,
                    PREVIEW_UPDATED_RESULT,
                    full["id"],
                    parked_store.STATUS_PENDING,
                ),
            )
            if int(cursor.rowcount or 0) > 0:
                full["status"] = parked_store.STATUS_FAILED
                full["result"] = PREVIEW_UPDATED_RESULT
                outdated.append(full)
    return outdated


def notify_outdated_mail_previews(rows: list[dict[str, Any]], path: Path) -> None:
    """旧预览行失效通知：多行合成一条，只写一次。"""
    try:
        from . import notifications as notifications_store

        count = len(rows)
        title = f"有 {count} 件待批准邮件需要重新发起"
        body = "预览规则已更新，请让助手重新发起。"
        first = rows[0]
        first_id = str(first.get("id") or "").strip() or None
        notifications_store.add_notification(
            title,
            body,
            "parked",
            first.get("sessionId"),
            action_label="查看" if first_id else "",
            action_ref=first_id,
            db_path=path,
        )
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响启动恢复
        logger.warning("写入旧预览失效通知失败：%s", exc)


def prepare_parked_params(tool: str, values: dict[str, Any]) -> dict[str, Any]:
    """A1：停放前的参数白名单与邮件解析（必须在去重与拿锁之前完成）。

    - 出现白名单外的键直接抛异常（不停放）；
    - ``mail_send`` 在停放时定死账户、收件人与回复主题，网络读取只在这里做一次；
    - 任何一步失败都抛异常，调用方退回原结果；
    - 返回给预览用的上下文（原信发件人、原主题、名字→地址映射）。
    """
    allowed = PARK_PARAM_WHITELISTS.get(tool)
    if allowed is not None:
        extra = sorted(str(key) for key in values if key not in allowed)
        if extra:
            raise ValueError(
                f"工具 {tool} 的待批准参数含不允许的键：{', '.join(extra)}"
            )
    if tool == "calendar_accept_invite":
        from .parked_calendar import prepare_calendar_accept_params

        return prepare_calendar_accept_params(values)
    if tool != "mail_send":
        return {}

    from tools import _mail_core, _mail_send

    account, account_error = _mail_core._resolve_account(values)
    if account_error is not None or account is None:
        message = ""
        if isinstance(account_error, dict):
            message = str(account_error.get("message") or "")
        raise RuntimeError(message or "解析邮箱账号失败")
    account_name = str(account.get("name") or "").strip()
    values["account"] = account_name

    recipients, contacts, recipient_error = _mail_send._resolve_recipients(
        values.get("to")
    )
    if recipient_error is not None:
        message = ""
        if isinstance(recipient_error, dict):
            message = str(recipient_error.get("message") or "")
        raise RuntimeError(message or "解析收件人失败")
    raw_entries = raw_mail_entries(values.get("to"))
    resolved_from: list[str] = []
    for index, entry in enumerate(raw_entries):
        if "@" in entry:
            resolved_from.append("")
        elif index < len(contacts):
            resolved_from.append(str(contacts[index][0] or "").strip() or entry)
        else:
            resolved_from.append(entry)
    values["to"] = ", ".join(recipients)
    context: dict[str, Any] = {
        "account": account_name,
        "recipients": list(recipients),
        "resolved_from": resolved_from,
    }

    reply_uid, reply_error = _mail_send._validate_reply_uid(values.get("reply_to_uid"))
    if reply_error is not None:
        raise RuntimeError(reply_error)
    if reply_uid is not None:
        original, load_error = _mail_send._load_reply_source(account, reply_uid)
        if load_error is not None or original is None:
            message = ""
            if isinstance(load_error, dict):
                message = str(load_error.get("message") or "")
            raise RuntimeError(message or "读取原邮件失败")
        original_subject = original.get("subject") or ""
        subject = values.get("subject", "")
        if not isinstance(subject, str):
            raise RuntimeError("subject 必须是字符串")
        values["subject"] = _mail_send._reply_subject(subject, original_subject)
        context["replyToUid"] = reply_uid
        context["replyFrom"] = original.get("from") or ""
        context["replySubject"] = original_subject
    return context


def raw_mail_entries(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []
