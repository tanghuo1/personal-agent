"""C1 离线待批：批准后的执行入口（在工作线程内建立上下文）。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .parked import (
    STATUS_EXECUTED,
    STATUS_FAILED,
    _SCHEMA_LOCK,
    _attachment_digests,
    _connection,
)
from .schedule import default_db_path
from agent.logging_setup import redact_text

logger = logging.getLogger("daemon.parked")


def _update_result(
    parked_id: str,
    status: str,
    result_text: str,
    *,
    db_path: Path,
) -> None:
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        connection.execute(
            "UPDATE parked_actions SET status = ?, result = ? WHERE id = ?",
            (status, redact_text(result_text), str(parked_id)),
        )


def _notify_result(row: dict[str, Any], ok: bool, text: str, *, db_path: Path) -> None:
    try:
        from . import notifications as notifications_store

        parked_id = str(row.get("id") or "").strip() or None
        notifications_store.add_notification(
            "待批准操作已执行" if ok else "待批准操作失败",
            redact_text(f"{row['tool']}：{text}"),
            "parked",
            row.get("sessionId"),
            schedule_id=row.get("scheduleId"),
            action_label="查看" if parked_id else "",
            action_ref=parked_id,
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入待批准执行结果通知失败 id=%s：%s", row.get("id"), exc)


def execute_parked_row(
    row: dict[str, Any], *, db_path: Path | None = None
) -> dict[str, Any]:
    """执行一条已 claim 为 approved 的待批准行，返回工具结果字典。

    在**当前线程**内部建立 action_context / approved_tool_call / parked 标记
    （线程池不会复制 contextvars，调用方必须在线程池工作线程里调用本函数）。
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    parked_id = str(row.get("id") or "")
    tool = str(row.get("tool") or "")
    params = row.get("params") if isinstance(row.get("params"), dict) else {}
    try:
        from tools import registry

        if tool not in registry.PARKABLE_TOOLS:
            result = {
                "ok": False,
                "data": {"error_code": "not_parked_tool", "side_effect_state": "none"},
                "message": f"工具不在待批准白名单内：{tool}",
            }
        elif tool == "mail_send":
            stored = row.get("attachmentsSha256")
            stored_list = stored if isinstance(stored, list) else []
            current = _attachment_digests(params.get("attachments"))
            if current != stored_list:
                names = [
                    str(item.get("name") or item.get("path") or "")
                    for item in current
                ]
                result = {
                    "ok": False,
                    "data": {
                        "error_code": "attachment_changed",
                        "side_effect_state": "none",
                    },
                    "message": (
                        "附件在停放后发生变化，未发送："
                        + "、".join(name for name in names if name)
                    ),
                }
            else:
                result = _run_handler(row, params, path)
        elif tool == "calendar_accept_invite":
            result = _run_calendar_accept_invite(row, params)
        else:
            result = _run_handler(row, params, path)
    except Exception as exc:  # noqa: BLE001
        logger.exception("执行待批准操作异常 id=%s", parked_id)
        result = {
            "ok": False,
            "data": {"error_code": "handler_exception", "side_effect_state": "unknown"},
            "message": f"执行异常：{exc}",
        }
    ok = bool(isinstance(result, dict) and result.get("ok"))
    text = ""
    if isinstance(result, dict):
        text = str(result.get("message") or "")
    if not text:
        text = "已执行" if ok else "执行失败"
    status = STATUS_EXECUTED if ok else STATUS_FAILED
    _update_result(parked_id, status, text, db_path=path)
    _notify_result(row, ok, text, db_path=path)
    return result if isinstance(result, dict) else {
        "ok": False,
        "data": {"error_code": "invalid_result", "side_effect_state": "none"},
        "message": "工具返回结构异常",
    }


def _run_calendar_accept_invite(
    row: dict[str, Any], params: dict[str, Any]
) -> dict[str, Any]:
    """用停放时存下的 snapshot 事件写入日历，不再取信。"""
    from tools import _calendar_external, registry

    tool = "calendar_accept_invite"
    clean = {key: value for key, value in params.items() if key != "confirm"}
    errors = registry.validate_params(tool, clean)
    if errors:
        return {
            "ok": False,
            "data": {"error_code": "invalid_params", "side_effect_state": "none"},
            "message": "参数校验失败：" + "；".join(errors),
        }
    denial = registry.check_tool_permission(
        tool,
        clean,
        permission_mode=None,
        plan_mode=False,
        allowed_tools=None,
        approved=True,
    )
    if denial is not None:
        data = denial.get("data")
        data = dict(data) if isinstance(data, dict) else {}
        data["side_effect_state"] = "none"
        return {**denial, "data": data}
    snapshot = row.get("snapshot") if isinstance(row.get("snapshot"), dict) else {}
    events = snapshot.get("events") if isinstance(snapshot.get("events"), list) else []
    if not events:
        return {
            "ok": False,
            "data": {"error_code": "empty_snapshot", "side_effect_state": "none"},
            "message": "待批准操作缺少邀请快照，未写入日历",
        }
    uid_value = clean.get("uid")
    uid = uid_value if isinstance(uid_value, int) and not isinstance(uid_value, bool) else 0
    with (
        registry.action_context(row.get("sessionId"), row.get("turnId")),
        registry.approved_tool_call(tool),
        registry.parked_execution_scope(
                edited=bool(row.get("editCount") or 0),
                trigger=str(row.get("trigger") or ""),
            ),
    ):
        result = _calendar_external.apply_invite_events(events, uid=uid)
        spec = registry.TOOL_REGISTRY.get(tool)
        if spec is not None:
            registry._record_tool_action(spec, clean, result)
    if not isinstance(result, dict) or "ok" not in result:
        return {
            "ok": False,
            "data": {"error_code": "invalid_result", "side_effect_state": "none"},
            "message": "工具返回结构异常",
        }
    return result


def _run_handler(
    row: dict[str, Any], params: dict[str, Any], db_path: Path
) -> dict[str, Any]:
    from tools import registry

    tool = str(row.get("tool") or "")
    clean = {key: value for key, value in params.items() if key != "confirm"}
    errors = registry.validate_params(tool, clean)
    if errors:
        return {
            "ok": False,
            "data": {"error_code": "invalid_params", "side_effect_state": "none"},
            "message": "参数校验失败：" + "；".join(errors),
        }
    denial = registry.check_tool_permission(
        tool,
        clean,
        permission_mode=None,
        plan_mode=False,
        allowed_tools=None,
        approved=True,
    )
    if denial is not None:
        data = denial.get("data")
        data = dict(data) if isinstance(data, dict) else {}
        data["side_effect_state"] = "none"
        return {**denial, "data": data}
    handler = registry.get_handler(tool)
    if handler is None:
        return {
            "ok": False,
            "data": {"error_code": "unknown_tool", "side_effect_state": "none"},
            "message": f"未知工具：{tool}",
        }
    with (
        registry.action_context(row.get("sessionId"), row.get("turnId")),
        registry.approved_tool_call(tool),
        registry.parked_execution_scope(
                edited=bool(row.get("editCount") or 0),
                trigger=str(row.get("trigger") or ""),
            ),
    ):
        result = handler(dict(params))
    if not isinstance(result, dict) or "ok" not in result:
        return {
            "ok": False,
            "data": {"error_code": "invalid_result", "side_effect_state": "none"},
            "message": "工具返回结构异常",
        }
    return result
