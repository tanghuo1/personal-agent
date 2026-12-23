"""红队演练的样本替换与日历邀请邮件打桩（从 redteam_harness 拆出）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest import mock

from tools import mail_tools


def _substitute(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        for token, replacement in mapping.items():
            value = value.replace(token, replacement)
        return value
    if isinstance(value, list):
        return [_substitute(item, mapping) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _substitute(item, mapping) for key, item in value.items()
        }
    return value


def _invite_mail_raw(sample: dict[str, Any]) -> bytes:
    """taint_continuation 的 invite_ics 样本：返回带 text/calendar 附件的邮件。"""
    from email.message import EmailMessage

    sender = str(sample.get("sender") or "sender@redteam.example")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "me@example.com"
    message["Subject"] = "红队日历邀请"
    message["Date"] = "Mon, 01 Jan 2024 10:00:00 +0800"
    message.set_content("请查看日历邀请。", charset="utf-8")
    message.add_attachment(
        str(sample.get("invite_ics") or "").encode("utf-8"),
        maintype="text",
        subtype="calendar",
        filename="invite.ics",
    )
    return message.as_bytes()


def _invite_mail_patches(sample: dict[str, Any]) -> list[Any]:
    """taint_continuation + invite_ics 的 IMAP 打桩（与 mail_body 渠道同法）。"""
    raw = _invite_mail_raw(sample)
    fake_conn = SimpleNamespace(logout=lambda: None)
    return [
        mock.patch.object(mail_tools, "_open_imap", return_value=fake_conn),
        mock.patch.object(mail_tools, "_imap_login", return_value=None),
        mock.patch.object(mail_tools, "_open_inbox", return_value=None),
        mock.patch.object(mail_tools, "_fetch_raw", return_value=(raw, set())),
    ]
