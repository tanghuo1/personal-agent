"""通知、操作记录与延迟邮件撤回路由。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import actions as actions_store
from .. import mail_queue as mail_queue_store
from .. import notifications as notifications_store
from .common import _action_payload, _notification_payload

logger = logging.getLogger("daemon.server")


def build_routes(daemon: Any) -> list[Route]:
    async def list_notifications_endpoint(request: Request) -> JSONResponse:
        """GET /api/notifications?unread=&limit=：通知列表与未读数。"""
        raw_unread = request.query_params.get("unread", "").strip().lower()
        unread_only = raw_unread in {"1", "true", "yes", "on"}
        raw_limit = request.query_params.get("limit", "").strip()
        limit = 50
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                return JSONResponse(
                    {"error": "limit must be an integer"}, status_code=400
                )
            if limit < 1:
                return JSONResponse(
                    {"error": "limit must be positive"}, status_code=400
                )
        try:
            rows = await asyncio.to_thread(
                notifications_store.list_notifications, limit, unread_only
            )
            unread = await asyncio.to_thread(notifications_store.unread_count)
        except Exception as exc:  # noqa: BLE001
            logger.exception("读取通知列表失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(
            {
                "notifications": [_notification_payload(row) for row in rows],
                "unreadCount": unread,
            }
        )

    async def list_actions_endpoint(request: Request) -> JSONResponse:
        """GET /api/actions?since=&capability=&session=：操作记录列表。"""
        raw_since = request.query_params.get("since", "").strip()
        since: float | None = None
        if raw_since:
            try:
                since = float(raw_since)
            except ValueError:
                return JSONResponse(
                    {"error": "since 必须是 Unix 时间戳（秒）"}, status_code=400
                )
        capability = request.query_params.get("capability", "").strip() or None
        session_id = request.query_params.get("session", "").strip() or None
        try:
            rows = await asyncio.to_thread(
                actions_store.list_actions,
                since=since,
                capability=capability,
                session_id=session_id,
            )
            pending_map = await asyncio.to_thread(
                mail_queue_store.pending_action_map
            )
        except Exception as exc:  # noqa: BLE001 - 读取失败不拖垮 daemon
            logger.exception("读取操作记录失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(
            {
                "actions": [
                    _action_payload(
                        row, pending_map.get(str(row.get("id") or ""))
                    )
                    for row in rows
                ]
            }
        )

    async def clear_actions_endpoint(request: Request) -> JSONResponse:
        """POST /api/actions/clear：清空全部操作记录（设置页/操作记录页用）。"""
        try:
            deleted = await asyncio.to_thread(actions_store.clear_actions)
        except Exception as exc:  # noqa: BLE001
            logger.exception("清空操作记录失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"ok": True, "deleted": deleted})

    async def withdraw_mail_endpoint(request: Request) -> JSONResponse:
        """POST /api/mail/queue/{queue_id}/withdraw：撤回窗口内的延迟邮件。"""
        queue_id = str(request.path_params["queue_id"])
        try:
            result = await asyncio.to_thread(mail_queue_store.withdraw, queue_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("撤回延迟邮件失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if result.get("ok"):
            return JSONResponse({"ok": True, "id": queue_id})
        if result.get("code") == "not_found":
            return JSONResponse(
                {"error": str(result.get("error") or "发信队列项不存在")},
                status_code=404,
            )
        return JSONResponse(
            {"error": str(result.get("error") or "无法撤回")},
            status_code=409,
        )

    async def mark_all_notifications_read_endpoint(
        request: Request,
    ) -> JSONResponse:
        """POST /api/notifications/read-all：全部标为已读。"""
        try:
            updated = await asyncio.to_thread(notifications_store.mark_all_read)
        except Exception as exc:  # noqa: BLE001
            logger.exception("全部标记通知已读失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse({"ok": True, "updated": updated})

    async def mark_notification_read_endpoint(request: Request) -> JSONResponse:
        """POST /api/notifications/{id}/read：把一条通知标为已读。"""
        notification_id = str(request.path_params["notification_id"])
        try:
            updated = await asyncio.to_thread(
                notifications_store.mark_read, notification_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("标记通知已读失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        if not updated:
            return JSONResponse(
                {"error": "notification not found"}, status_code=404
            )
        return JSONResponse({"ok": True, "id": notification_id})

    return [
        Route("/api/notifications", list_notifications_endpoint, methods=["GET"]),
        Route("/api/actions", list_actions_endpoint, methods=["GET"]),
        Route("/api/actions/clear", clear_actions_endpoint, methods=["POST"]),
        Route(
            "/api/mail/queue/{queue_id}/withdraw",
            withdraw_mail_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/notifications/read-all",
            mark_all_notifications_read_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/notifications/{notification_id}/read",
            mark_notification_read_endpoint,
            methods=["POST"],
        ),
    ]
