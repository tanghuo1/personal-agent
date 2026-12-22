"""C1 离线待批：守卫停放作用域与上下文辅助（从 registry.py 拆出）。"""

from __future__ import annotations

import contextlib
import contextvars
import logging
from typing import Any, Callable

logger = logging.getLogger("tools.registry")

# C1：白名单工具（可存为待批准操作）。
PARKABLE_TOOLS: frozenset[str] = frozenset({"calendar_add", "mail_send"})

# C1：daemon 在轮次内提供的停放回调；没有回调（CLI/裸内核）时行为不变。
_PARK_CALLBACK: contextvars.ContextVar[Callable[..., Any] | None] = contextvars.ContextVar(
    "park_unconfirmed_callback", default=None
)

# C1：标记当前执行来自「待批准操作」批准后的回放（操作记录 summary 加前缀）。
_PARKED_EXECUTION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "parked_execution", default=False
)


@contextlib.contextmanager
def park_unconfirmed_scope(callback: Callable[..., Any] | None):
    """在 ``with`` 作用域内为守卫提供「停放回调」。

    callback 签名 ``(tool, params, denial, reason) -> dict | None``；返回
    parked 工具结果时替换守卫的 needs_confirmation 结果。没有回调时守卫保持
    原行为（CLI、裸内核、直接调用）。
    """
    token = _PARK_CALLBACK.set(callback)
    try:
        yield
    finally:
        _PARK_CALLBACK.reset(token)


@contextlib.contextmanager
def parked_execution_scope():
    """在 ``with`` 作用域内标记正在执行待批准操作。"""
    token = _PARKED_EXECUTION.set(True)
    try:
        yield
    finally:
        _PARKED_EXECUTION.reset(token)


def is_parked_execution() -> bool:
    """当前调用是否来自待批准操作的批准后执行。"""
    return bool(_PARKED_EXECUTION.get())


def park_unconfirmed_enabled() -> bool:
    """偏好 ``parkUnconfirmedActions``（默认 true）；读取失败按开启处理。"""
    try:
        from agent.memory import load_preferences

        return bool(load_preferences().get("parkUnconfirmedActions", True))
    except Exception:  # noqa: BLE001
        return True


def maybe_park_guard_denial(
    name: str, values: dict[str, Any], denial: dict[str, Any]
) -> dict[str, Any] | None:
    """C1：auto 守卫 needs_confirmation（tainted/unknown_recipient）时停放。

    只有白名单工具、设置开启、当前作用域有停放回调时才改写结果；其余情况
    返回 None，调用方继续返回原 denial。
    """
    if name not in PARKABLE_TOOLS:
        return None
    data = denial.get("data") if isinstance(denial, dict) else None
    if not isinstance(data, dict) or not data.get("needs_confirmation"):
        return None
    reason = str(data.get("reason") or "")
    if reason not in {"tainted", "unknown_recipient"}:
        return None
    callback = _PARK_CALLBACK.get()
    if callback is None:
        return None
    if not park_unconfirmed_enabled():
        return None
    try:
        parked = callback(name, dict(values), dict(denial), reason)
    except Exception as exc:  # noqa: BLE001 - 停放失败回退原守卫结果
        logger.warning("停放待批准操作失败 name=%s：%s", name, exc)
        return None
    return parked if isinstance(parked, dict) else None


def parked_summary_kwargs(
    name: str, values: dict[str, Any], result: Any, capabilities: frozenset[str]
) -> dict[str, Any]:
    """待批准执行时给操作记录 summary 加「[待批准]」前缀。"""
    if not is_parked_execution():
        return {}
    from daemon.actions import build_action_summary

    result_dict = result if isinstance(result, dict) else {"ok": False}
    base_summary, _base_target = build_action_summary(
        name, values, result_dict, capabilities
    )
    if not base_summary.startswith("[待批准]"):
        base_summary = f"[待批准] {base_summary}"
    return {"summary": base_summary}
