"""A2：daemon 发往客户端的参数脱敏出口。

发给客户端、写进 events.db 与 approvals 表的参数一律先经 :func:`redact_params`
递归对字符串值调用 ``agent.logging_setup.redact_text``；内部的风险评估与工具执行
继续使用原始参数。
"""

from __future__ import annotations

from typing import Any


def redact_params(value: Any) -> Any:
    """递归返回字符串值已过 ``redact_text`` 的副本；不修改入参。"""
    if isinstance(value, str):
        if not value:
            return value
        try:
            from agent.logging_setup import redact_text
        except Exception:  # noqa: BLE001 - 脱敏不可用时保留原值
            return value
        return redact_text(value)
    if isinstance(value, dict):
        return {key: redact_params(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_params(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_params(item) for item in value)
    return value


__all__ = ["redact_params"]
