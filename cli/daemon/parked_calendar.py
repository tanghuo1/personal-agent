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
