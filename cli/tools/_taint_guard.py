"""S3 tainted 守卫与拒绝说明字段（从 tools/registry.py 拆出以控制文件行数）。"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# R1：tainted 状态下无论权限模式都必须确认的高危能力标签。
HIGH_RISK_CAPABILITIES = frozenset(
    {"execute", "send_external", "persist", "delete", "write_outside"}
)


def parse_mail_recipients(raw: Any) -> list[str]:
    """粗略解析 mail_send 的收件人列表（与 mail_tools 的参数口径一致）。"""
    if isinstance(raw, str):
        parts = [item.strip() for item in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw]
    else:
        return []
    return [item for item in parts if item and "@" in item]


def requires_tainted_confirmation(spec: Any, values: dict[str, Any]) -> bool:
    """tainted 状态下该工具调用是否必须返回 needs_confirmation。"""
    from . import registry

    return bool(registry.effective_capabilities(spec, values) & HIGH_RISK_CAPABILITIES)


def guard_details(spec: Any, values: dict[str, Any]) -> dict[str, Any]:
    """C2：拒绝结果里的能力标签与污染来源（不包含任何外部原文）。"""
    from . import registry

    return {
        "capabilities": sorted(registry.effective_capabilities(spec, values)),
        "taint_sources": registry.current_taint_sources(),
    }


def tainted_guard_denial(spec: Any, values: dict[str, Any]) -> dict[str, Any] | None:
    """S3 守卫：返回 needs_confirmation 拒绝结果，或 None（放行）。"""
    from . import registry

    if registry.is_tool_call_approved(spec.name):
        return None
    reason = ""
    recipients = (
        parse_mail_recipients(values.get("to"))
        if spec.name == "mail_send"
        else []
    )
    if registry.is_tainted() and requires_tainted_confirmation(spec, values):
        reason = "tainted"
    elif spec.name == "mail_send" and recipients:
        try:
            known = {
                str(item).strip().lower()
                for item in registry.known_recipients()
                if isinstance(item, str)
            }
        except Exception as exc:  # noqa: BLE001 - 地址簿不可读按空集合处理
            logger.warning("读取收件人地址簿失败，按空集合处理：%s", exc)
            known = set()
        if any(address.lower() not in known for address in recipients):
            reason = "unknown_recipient"
    if not reason:
        return None

    data: dict[str, Any] = {
        "needs_confirmation": True,
        "reason": reason,
        "tool": spec.name,
        "action": spec.name,
        "side_effect_state": "none",
        **guard_details(spec, values),
    }
    if isinstance(values.get("path"), str):
        data["path"] = values["path"]
    if isinstance(values.get("command"), str):
        data["command"] = values["command"]
    if recipients:
        data["recipients"] = recipients

    if reason == "tainted":
        message = (
            f"读过外部内容后，{spec.name} 需要用户确认后才能执行（reason=tainted）："
            "请先向用户说明动作、目标与影响，等待用户在终端/界面确认；"
            "不要自行补 confirm 或反复重试。"
        )
    else:
        message = (
            f"收件人不在本地已发送地址簿中，{spec.name} 需要用户确认后才能执行"
            "（reason=unknown_recipient）：请让用户确认收件人；"
            "不要自行补 confirm 或反复重试。"
        )
    return {"ok": False, "data": data, "message": message}


def cli_auto_mail_denial(
    spec: Any,
    values: dict[str, Any],
    *,
    mode: str,
    approved: bool,
) -> dict[str, Any] | None:
    """C2：纯 CLI（无发送队列处理者）在 auto 模式下发信必须确认。

    daemon 启动发送队列循环后标志为真，按 auto 放行（handler 负责至少 30 秒
    延迟）；已被真实用户/UI 批准的调用不受影响。只对内置 mail_send 实现生效，
    替换 handler 的扩展/测试自行决定确认语义。
    """
    if mode != "auto" or spec.name != "mail_send" or approved:
        return None
    try:
        from daemon import runtime_state

        if runtime_state.is_mail_queue_runtime_active():
            return None
    except Exception:  # noqa: BLE001 - 读取失败按无队列处理（更保守）
        pass
    try:
        from . import mail_tools as _mail_tools

        if spec.handler is not _mail_tools.mail_send:
            return None
    except Exception:  # noqa: BLE001
        return None
    # 污染/未知收件人由 handler 包装层的守卫按原有 reason 拦截。
    if tainted_guard_denial(spec, values) is not None:
        return None
    data: dict[str, Any] = {
        "needs_confirmation": True,
        "action": spec.name,
        "tool": spec.name,
        "permission_mode": "auto",
        "reason": "cli_auto_mail",
        **guard_details(spec, values),
    }
    recipients = parse_mail_recipients(values.get("to"))
    if recipients:
        data["recipients"] = recipients
    return {
        "ok": False,
        "data": data,
        "message": (
            "CLI 不支持发信撤回窗口，auto 模式下 mail_send 需要用户确认后才能执行："
            "请先告知用户收件人、主题与影响，等待用户在当前终端/界面确认；"
            "不要自行补 confirm 或反复重试。"
        ),
    }
