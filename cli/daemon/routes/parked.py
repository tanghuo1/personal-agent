"""C1 待批准操作路由：列表、批准执行、拒绝（仅桌面端令牌可访问）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import parked as parked_store
from ..parked_edit import edit_parked
from ..redaction import redact_params

logger = logging.getLogger("daemon.server")


def _error_response(result: dict[str, Any]) -> JSONResponse:
    code = str(result.get("code") or "")
    message = redact_params(str(result.get("error") or "操作失败"))
    if code == "not_found":
        return JSONResponse({"error": message}, status_code=404)
    if code in {"conflict", "expired"}:
        return JSONResponse({"error": message}, status_code=409)
    return JSONResponse({"error": message}, status_code=502)


def build_routes(daemon: Any) -> list[Route]:
    async def list_parked_endpoint(request: Request) -> JSONResponse:
        """GET /api/parked：待批准操作列表（不含原始 params）。"""
        del request
        try:
            items = await asyncio.to_thread(
                parked_store.list_parked, db_path=daemon.store.db_path
            )
        except Exception as exc:  # noqa: BLE001 - 读取失败不拖垮 daemon
            logger.exception("读取待批准列表失败")
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(redact_params({"parked": items}))

    async def get_parked_endpoint(request: Request) -> JSONResponse:
        """GET /api/parked/{parked_id}：单条待批准行（公开字段，用于通知直达定位）。"""
        parked_id = str(request.path_params["parked_id"])
        try:
            item = await asyncio.to_thread(
                parked_store.get_parked,
                parked_id,
                db_path=daemon.store.db_path,
                public=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("读取待批准操作失败 id=%s", parked_id)
            return JSONResponse({"error": redact_params(str(exc))}, status_code=502)
        if item is None:
            return JSONResponse({"error": "待批准操作不存在"}, status_code=404)
        return JSONResponse(redact_params({"parked": item}))

    async def approve_parked_endpoint(request: Request) -> JSONResponse:
        """POST /api/parked/{id}/approve：原子批准并在工作线程里执行。"""
        parked_id = str(request.path_params["parked_id"])
        try:
            result = await asyncio.to_thread(
                parked_store.approve_parked,
                parked_id,
                db_path=daemon.store.db_path,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("批准待批准操作失败 id=%s", parked_id)
            return JSONResponse(
                {"error": redact_params(str(exc))}, status_code=502
            )
        if "code" in result and not result.get("parked"):
            return _error_response(result)
        return JSONResponse(redact_params(result))

    async def reject_parked_endpoint(request: Request) -> JSONResponse:
        """POST /api/parked/{id}/reject：原子拒绝，不执行。"""
        parked_id = str(request.path_params["parked_id"])
        try:
            result = await asyncio.to_thread(
                parked_store.reject_parked,
                parked_id,
                db_path=daemon.store.db_path,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("拒绝待批准操作失败 id=%s", parked_id)
            return JSONResponse(
                {"error": redact_params(str(exc))}, status_code=502
            )
        if not result.get("ok"):
            return _error_response(result)
        return JSONResponse(redact_params(result))

    async def edit_parked_endpoint(request: Request) -> JSONResponse:
        """POST /api/parked/{id}/edit：用户改完再批（与 approve 同一 x-pa-token 鉴权）。"""
        parked_id = str(request.path_params["parked_id"])
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "请求体不是合法 JSON"}, status_code=400)
        try:
            result = await asyncio.to_thread(
                edit_parked,
                parked_id,
                body,
                db_path=daemon.store.db_path,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("编辑待批准操作失败 id=%s", parked_id)
            return JSONResponse(
                {"error": redact_params(str(exc))}, status_code=500
            )
        status = int(result.get("http_status") or (200 if result.get("ok") else 400))
        payload = {key: value for key, value in result.items() if key != "http_status"}
        return JSONResponse(redact_params(payload), status_code=status)

    return [
        Route("/api/parked", list_parked_endpoint, methods=["GET"]),
        Route("/api/parked/{parked_id}", get_parked_endpoint, methods=["GET"]),
        Route(
            "/api/parked/{parked_id}/approve",
            approve_parked_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/parked/{parked_id}/reject",
            reject_parked_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/parked/{parked_id}/edit",
            edit_parked_endpoint,
            methods=["POST"],
        ),
    ]
