"""C1：接受日历邀请停放前的只读取信与快照准备（parked.py 拆分）。"""

from __future__ import annotations

from typing import Any


def prepare_calendar_accept_params(values: dict[str, Any]) -> dict[str, Any]:
    """停放前取一次邀请并解析成快照；失败抛异常（不停放）。

    固定解析出的账户与文件夹到 params，返回预览/入库用的 ``snapshot`` 上下文。
    """
    from tools import _calendar_external

    try:
        snapshot = _calendar_external.read_invite_snapshot(values)
    except Exception as exc:  # noqa: BLE001 - 任何失败都让调用方退回原守卫结果
        raise RuntimeError(str(exc)) from exc
    source = snapshot.get("source") if isinstance(snapshot.get("source"), dict) else {}
    if source.get("account"):
        values["account"] = str(source["account"])
    if source.get("folder"):
        values["folder"] = str(source["folder"])
    return {"snapshot": snapshot}


def display_preview(row: dict[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
    """C2：公开预览在显示时按当前日历现算冲突（不写回数据库）。

    A2：只对 ``pending`` 行现算；``deadline`` 超出后沿用已存预览并标 ``truncated``。
    """
    preview = row.get("preview") if isinstance(row.get("preview"), dict) else {}
    tool = str(row.get("tool") or "")
    if tool not in ("calendar_add", "calendar_accept_invite"):
        return preview
    if row.get("status", "pending") != "pending":
        return preview
    try:
        from tools import approval_previews

        return approval_previews.refresh_parked_conflicts(
            tool,
            preview,
            params=row.get("params") if isinstance(row.get("params"), dict) else {},
            snapshot=row.get("snapshot") if isinstance(row.get("snapshot"), dict) else {},
            deadline=deadline,
        )
    except Exception:  # noqa: BLE001 - 现算失败退回已存预览
        return preview
