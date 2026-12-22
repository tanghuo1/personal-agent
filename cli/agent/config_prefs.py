"""用户偏好读取辅助（发信撤回窗口旧值夹取与一次性告警）。"""

from __future__ import annotations

import logging

from .config_constants import MAX_MAIL_SEND_DELAY_SECONDS

logger = logging.getLogger("agent.config")

# B2：旧偏好超过上限时只在本进程第一次打 WARNING，避免每次读配置都刷屏。
_mail_send_delay_clamp_warned = False


def clamp_mail_send_delay_preference(value: float) -> float:
    """把超过上限的旧偏好夹到上限；同一进程只打一次 WARNING。

    参数：value 为偏好里读到的有限非负数。
    返回：夹取后的秒数（即上限）。
    """
    global _mail_send_delay_clamp_warned
    if not _mail_send_delay_clamp_warned:
        _mail_send_delay_clamp_warned = True
        logger.warning(
            "偏好 mailSendDelaySeconds=%s 超过上限 %s 秒，已按 %s 秒生效",
            value,
            MAX_MAIL_SEND_DELAY_SECONDS,
            MAX_MAIL_SEND_DELAY_SECONDS,
        )
    return MAX_MAIL_SEND_DELAY_SECONDS


__all__ = ["clamp_mail_send_delay_preference"]
