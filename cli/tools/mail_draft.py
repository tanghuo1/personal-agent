"""第八轮 C1：``mail_draft`` 工具实现（助手起草、用户批准后发送）。

``mail_draft`` 参数与 ``mail_send`` 完全相同，但**从不直接发信**：
只通过 daemon 的停放回调生成一条 ``tool="mail_send", trigger="draft"`` 的
待批准行；准备、预览（version 4）、去重、附件摘要、snapshot、editable
全部沿用 ``park_action`` 的现有 ``mail_send`` 停放逻辑。

- 有停放回调（桌面端 daemon Runtime）时才可用；没有回调（CLI、裸内核）
  返回错误「起草为待批准只在桌面端可用，请改用聊天给出草稿文字」。
- 不受「离线待批」开关影响（``honor_toggle=False``）。
- 返回给模型的成功内容只含 ``parked_id``、``trigger="draft"``、打码后的
  收件人与一句固定提示，绝不含正文。
- 超出草稿限额返回 ``ok=False``、``error_code="draft_limit"``。
"""

from __future__ import annotations

import logging
from typing import Any

from . import fail, ok
from .parked_scope import _PARK_CALLBACK

logger = logging.getLogger("tools.mail_draft")

NO_CALLBACK_MESSAGE = "起草为待批准只在桌面端可用，请改用聊天给出草稿文字"
DRAFT_OK_MESSAGE = "已存为待批准草稿，用户批准后才会发送"

_MAIL_DRAFT_PASSTHROUGH_KEYS = (
    "account",
    "to",
    "subject",
    "body",
    "reply_to_uid",
    "attachments",
    "html_body",
)


def _mask_recipients(raw_to: Any) -> list[str]:
    from .briefing_tools import _masked_emails

    return _masked_emails(raw_to)


def mail_draft(params: dict[str, Any]) -> dict[str, Any]:
    """把邮件草稿存为待批准行；从不发信，仅桌面端（有停放回调）可用。"""
    if not isinstance(params, dict):
        return fail("params 必须是 dict 类型")
    callback = _PARK_CALLBACK.get()
    if callback is None:
        return fail(
            NO_CALLBACK_MESSAGE,
            {"error_code": "draft_unavailable", "side_effect_state": "none"},
        )
    values = {
        key: params[key]
        for key in _MAIL_DRAFT_PASSTHROUGH_KEYS
        if key in params and params[key] is not None
    }
    denial = {"data": {}}
    try:
        result = callback(
            "mail_draft",
            values,
            denial,
            "draft",
            trigger="draft",
            honor_toggle=False,
        )
    except Exception as exc:  # noqa: BLE001 - 兜底错误码识别
        code = str(getattr(exc, "code", "") or "")
        if code == "draft_limit":
            return fail(str(exc), {"error_code": "draft_limit", "side_effect_state": "none"})
        logger.warning("mail_draft 停放回调异常：%s", exc)
        return fail(
            f"草稿保存失败：{exc}",
            {"error_code": "draft_park_failed", "side_effect_state": "none"},
        )
    if not isinstance(result, dict):
        return fail(
            "草稿保存失败：停放回调不可用",
            {"error_code": "draft_park_failed", "side_effect_state": "none"},
        )
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if result.get("ok") is not True:
        error_code = str(data.get("error_code") or "draft_park_failed")
        message = str(result.get("message") or "草稿保存失败")
        return fail(message, {"error_code": error_code, "side_effect_state": "none"})
    recipients = data.get("recipients")
    if not isinstance(recipients, list):
        recipients = _mask_recipients(values.get("to"))
    to_value = data.get("to")
    masked_to = _mask_recipients(to_value) if to_value is not None else recipients
    # 写死返回结构：只含 parked_id、trigger、打码收件人与固定一句话，绝不含正文。
    return ok(
        {
            "parked_id": str(data.get("parked_id") or ""),
            "trigger": "draft",
            "recipients": masked_to,
            "to": masked_to,
            "message": DRAFT_OK_MESSAGE,
        },
        DRAFT_OK_MESSAGE,
    )
