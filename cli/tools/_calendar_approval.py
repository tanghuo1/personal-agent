"""calendar_accept_invite 实时审批的一次性令牌绑定。

预览取信解析一次并把规范化事件列表的 sha256 登记到服务端内存；用户批准
后 handler 重新解析并比较摘要，不一致（批准后邮件被换掉）就拒绝写入。
绑定只存在进程内存中，令牌随机、一次性、带 TTL 与容量上限，绝不接受
模型参数里的任何令牌。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any

APPROVAL_BINDING_TTL_SECONDS = 600
MAX_APPROVAL_BINDINGS = 128

_BINDINGS: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_LOCK = threading.Lock()


def _now() -> float:
    """返回绑定时钟；测试可替换以模拟过期。"""
    return time.monotonic()


def _canonical_events(events: Any) -> list[dict[str, Any]]:
    """只保留内容字段并固定键序，用于计算规范化事件列表摘要。"""
    normalized: list[dict[str, Any]] = []
    for item in events if isinstance(events, list) else []:
        if not isinstance(item, dict):
            continue
        normalized.append(
            {
                "all_day": bool(item.get("all_day", False)),
                "end": str(item.get("end") or ""),
                "location": str(item.get("location") or ""),
                "note": str(item.get("note") or ""),
                "rrule": str(item.get("rrule") or ""),
                "start": str(item.get("start") or ""),
                "title": str(item.get("title") or ""),
                "uid": str(item.get("uid") or ""),
            }
        )
    return normalized


def events_digest(events: Any) -> str:
    """规范化事件列表（仅内容字段）的 sha256。"""
    payload = json.dumps(
        _canonical_events(events),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def remember_invite_binding(events: Any) -> str:
    """登记一条预览绑定并返回一次性令牌；淘汰过期与最旧条目。"""
    token = secrets.token_urlsafe(32)
    now = _now()
    with _LOCK:
        expired = [key for key, item in _BINDINGS.items() if now >= item[1]]
        for key in expired:
            del _BINDINGS[key]
        _BINDINGS[token] = (events_digest(events), now + APPROVAL_BINDING_TTL_SECONDS)
        while len(_BINDINGS) > MAX_APPROVAL_BINDINGS:
            _BINDINGS.popitem(last=False)
    return token


def take_invite_binding(
    token: str | None, events: Any
) -> tuple[bool, str | None]:
    """按审批上下文令牌校验并一次性消费绑定。

    返回 ``(True, None)`` 表示摘要一致且已消费；否则返回 ``(False, code)``，
    ``code`` 为 ``approval_binding_missing``（缺失/过期/已使用）或
    ``approval_snapshot_changed``（事件内容与审批预览不一致）。
    """
    if not isinstance(token, str) or not token:
        return False, "approval_binding_missing"
    now = _now()
    with _LOCK:
        binding = _BINDINGS.get(token)
        if binding is None:
            return False, "approval_binding_missing"
        expected, expires = binding
        expired = now >= expires
        mismatch = expected != events_digest(events)
        if expired or mismatch:
            _BINDINGS.pop(token, None)
        if expired:
            return False, "approval_binding_missing"
        if mismatch:
            return False, "approval_snapshot_changed"
        _BINDINGS.pop(token, None)
        return True, None


def discard_invite_binding(token: str | None) -> None:
    """丢弃指定令牌的绑定（校验失败或异常时使用）。"""
    if not isinstance(token, str) or not token:
        return
    with _LOCK:
        _BINDINGS.pop(token, None)


def clear_invite_bindings() -> None:
    """清空绑定（测试隔离用；生产路径只按 TTL/上限淘汰）。"""
    with _LOCK:
        _BINDINGS.clear()


__all__ = [
    "clear_invite_bindings",
    "discard_invite_binding",
    "events_digest",
    "remember_invite_binding",
    "take_invite_binding",
]
