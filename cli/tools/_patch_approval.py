"""apply_patch 审批预览绑定状态（patch_tool 拆分）。"""
from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from ._patch_parse import (
    APPROVAL_BINDING_TTL_SECONDS,
    MAX_APPROVAL_BINDINGS,
    _PreparedFile,
)


@dataclass(frozen=True)
class _ApprovalBinding:
    """服务端保存的「本次审批预览」快照，只由 :func:`approval_preview` 创建。

    绑定按随机一次性令牌索引（不是补丁摘要），记录审批时看到的精确目标
    集合与前后哈希；同一补丁预览两次会得到两个独立绑定，互不覆盖。
    ``apply_patch`` 在 ask 模式下只能消费审批上下文提供的令牌，绝不接受
    模型参数里的任何令牌/哈希/路径字段。
    """

    paths: tuple[str, ...]
    targets: tuple[str, ...]
    hashes: tuple[tuple[str, str, str], ...]
    created: float
    expires: float


# 审批绑定只存在进程内存中：进程重启后必须重新预览/审批。条目有上限，
# 过期或最旧的先淘汰；所有读写都在锁内完成，daemon 并发 turn 安全。
_APPROVAL_BINDINGS: "OrderedDict[str, _ApprovalBinding]" = OrderedDict()
_APPROVAL_BINDINGS_LOCK = threading.Lock()


def _now() -> float:
    """返回绑定时钟；测试可替换以模拟过期。"""
    return time.monotonic()


def _remember_approval_binding(prepared: tuple[_PreparedFile, ...]) -> str:
    """保存一条新绑定并返回其一次性令牌；淘汰过期/最旧条目。"""
    token = secrets.token_urlsafe(32)
    now = _now()
    binding = _ApprovalBinding(
        paths=tuple(item.path for item in prepared),
        targets=tuple(str(item.target) for item in prepared),
        hashes=tuple(
            (item.path, item.before_sha256, item.after_sha256) for item in prepared
        ),
        created=now,
        expires=now + APPROVAL_BINDING_TTL_SECONDS,
    )
    with _APPROVAL_BINDINGS_LOCK:
        expired_keys = [
            key for key, item in _APPROVAL_BINDINGS.items() if now >= item.expires
        ]
        for key in expired_keys:
            del _APPROVAL_BINDINGS[key]
        _APPROVAL_BINDINGS[token] = binding
        while len(_APPROVAL_BINDINGS) > MAX_APPROVAL_BINDINGS:
            _APPROVAL_BINDINGS.popitem(last=False)
    return token


def _take_approval_binding(
    token: str | None, prepared: tuple[_PreparedFile, ...]
) -> tuple[_ApprovalBinding | None, str | None]:
    """按审批上下文令牌校验并一次性消费匹配的绑定。

    返回 ``(binding, None)`` 表示匹配且已消费；否则返回 ``(None, error_code)``，
    ``error_code`` 为 ``approval_binding_missing``（令牌缺失/不存在/已过期/
    已使用）或 ``approval_snapshot_changed``（路径/目标/前后哈希与审批快照
    不一致）。任何失败都会先丢弃该令牌对应绑定，避免失败后继续复用。
    绝不按补丁摘要回退查找。
    """
    if not isinstance(token, str) or not token:
        return None, "approval_binding_missing"
    now = _now()
    with _APPROVAL_BINDINGS_LOCK:
        binding = _APPROVAL_BINDINGS.get(token)
        if binding is None:
            return None, "approval_binding_missing"
        expired = now >= binding.expires
        paths = tuple(item.path for item in prepared)
        targets = tuple(str(item.target) for item in prepared)
        hashes = tuple(
            (item.path, item.before_sha256, item.after_sha256) for item in prepared
        )
        mismatch = (
            binding.paths != paths
            or binding.targets != targets
            or binding.hashes != hashes
        )
        if expired or mismatch:
            del _APPROVAL_BINDINGS[token]
        if expired:
            return None, "approval_binding_missing"
        if mismatch:
            return None, "approval_snapshot_changed"
        del _APPROVAL_BINDINGS[token]
        return binding, None


def _clear_approval_bindings() -> None:
    """清空绑定（测试隔离用；生产路径只按 TTL/上限淘汰）。"""
    with _APPROVAL_BINDINGS_LOCK:
        _APPROVAL_BINDINGS.clear()


def _discard_approval_binding(token: str | None) -> None:
    """丢弃指定令牌的绑定：失败的 apply 不得留下可复用的审批快照。"""
    if not isinstance(token, str) or not token:
        return
    with _APPROVAL_BINDINGS_LOCK:
        _APPROVAL_BINDINGS.pop(token, None)


def discard_approval_binding(token: str | None) -> None:
    """丢弃一次性审批令牌对应的绑定（审批后校验失败时使用）。"""
    _discard_approval_binding(token)
